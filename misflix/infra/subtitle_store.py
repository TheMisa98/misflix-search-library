"""Estado persistente del gestor de subtitulos, en PostgreSQL o SQLite.

Una base y no un JSON porque el proceso en segundo plano y los comandos
manuales (`misflix subs status`, `misflix subs run --path ...`) pueden
escribir a la vez, y un JSON reescrito entero perderia una de las dos
escrituras, o quedaria corrupto si se corta a mitad. Con
`MISFLIX_DATABASE_URL` configurada vive en PostgreSQL (la base `misflix`
del contenedor `lab-postgres`); sin ella, en el SQLite de siempre
(`subs.db`), que es lo que usan los tests. El SQL es el mismo: lo que
cambia entre los dos motores lo resuelve `infra/sql.py` (ver
`docs/DECISIONS.md`).

Guarda:

- `videos`: el estado de cada video (con size/mtime para detectar si el
  archivo cambio y hay que reevaluarlo).
- `probes`: la salida de ffprobe cacheada (leer la cabecera de ~1700 videos
  en el disco NTFS tarda ~2 minutos; con cache, un rescan es casi gratis).
- `attempts`: cada candidato probado y su veredicto, para no volver a bajar
  uno que ya se sabe que no sirve.
- `searches`: busquedas cacheadas por un tiempo (subdivx no cambia tan seguido).
- `actions`: registro de cada archivo escrito o movido a respaldo, para
  poder deshacer a mano.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from misflix.core.models import SubtitleCandidate
from misflix.core.subtitles.media import MediaInfo, StreamInfo
from misflix.infra.spanish_detection import SpanishDetection
from misflix.infra.sql import (
    Database,
    SqliteDatabase,
    as_float,
    as_int,
    as_optional_text,
    as_text,
    create_schema,
    upsert_sql,
)

# Los tipos `{bigint}`, `{real}` e `{id}` los resuelve `create_schema` segun el motor:
# un video de 20 GB no entra en el INTEGER de 32 bits de PostgreSQL.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    path TEXT PRIMARY KEY,
    size {bigint} NOT NULL,
    mtime {real} NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    subtitle_path TEXT,
    reference TEXT,
    score {real},
    updated_at TEXT NOT NULL,
    retry_after TEXT,
    sidecars TEXT NOT NULL DEFAULT '',
    detected TEXT NOT NULL DEFAULT '',
    verifier INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS detections (
    path TEXT PRIMARY KEY,
    size {bigint} NOT NULL,
    mtime {real} NOT NULL,
    tools TEXT NOT NULL,
    audio_languages TEXT NOT NULL,
    burned_language TEXT
);
CREATE TABLE IF NOT EXISTS probes (
    path TEXT PRIMARY KEY,
    size {bigint} NOT NULL,
    mtime {real} NOT NULL,
    info TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    video_path TEXT NOT NULL,
    source TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    score {real},
    tried_at TEXT NOT NULL,
    verifier INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (video_path, source, candidate_id)
);
CREATE TABLE IF NOT EXISTS searches (
    source TEXT NOT NULL,
    query TEXT NOT NULL,
    results TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (source, query)
);
CREATE TABLE IF NOT EXISTS actions (
    id {id},
    at TEXT NOT NULL,
    video_path TEXT NOT NULL,
    action TEXT NOT NULL,
    file TEXT,
    backup TEXT,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS videos_status ON videos (status);
"""


@dataclass(frozen=True)
class VideoRecord:
    """Estado guardado de un video.

    Attributes:
        path: Ruta del video.
        size: Tamaño del archivo cuando se evaluo.
        mtime: mtime del archivo cuando se evaluo.
        status: Estado (ver `SubtitleStatus` en `core/services/subtitle_service.py`).
        detail: Explicacion legible del estado.
        subtitle_path: Subtitulo español resultante, si hay.
        reference: Contra que se verifico ("subtitulos"/"audio"), si se verifico.
        score: Puntaje de la verificacion, si se verifico.
        updated_at: Cuando se actualizo (ISO, UTC).
        retry_after: Antes de esto no se reintenta (ISO, UTC), o None.
        sidecars: Firma de los .srt que habia al lado del video al evaluarlo
            (si cambia, por ejemplo porque el usuario agrego uno a mano, el
            video se reevalua).
        detected: Detecciones de español que se pudieron correr al evaluarlo
            ("ocr,voz"); si despues se instala una herramienta que faltaba,
            el video se reevalua.
        verifier: Version de la verificacion con que se evaluo (ver
            `VERIFIER_VERSION` en `core/subtitles/sync.py`); si la
            verificacion mejora, un video dudoso o sin encontrar se reevalua.
    """

    path: str
    size: int
    mtime: float
    status: str
    detail: str = ""
    subtitle_path: str | None = None
    reference: str | None = None
    score: float | None = None
    updated_at: str = ""
    retry_after: str | None = None
    sidecars: str = ""
    detected: str = ""
    verifier: int = 1


@dataclass(frozen=True)
class ActionRecord:
    """Un cambio hecho en la biblioteca.

    Attributes:
        at: Cuando (ISO, UTC).
        video_path: Video afectado.
        action: Que se hizo ("escrito", "respaldado", ...).
        file: Archivo escrito o movido.
        backup: Donde quedo la copia de respaldo, si hubo.
        detail: Explicacion.
    """

    at: str
    video_path: str
    action: str
    file: str | None
    backup: str | None
    detail: str


@dataclass(frozen=True)
class AttemptRecord:
    """Un candidato de subtitulo probado para un video.

    Attributes:
        source: Provider del candidato ("subdivx").
        candidate_id: Id del candidato en el provider.
        verdict: Veredicto de la verificacion (ver `SyncVerdict`) o motivo de descarte.
        score: Puntaje de la verificacion, si la hubo.
        tried_at: Cuando se probo (ISO, UTC).
        verifier: Version de la verificacion con que se probo.
    """

    source: str
    candidate_id: str
    verdict: str
    score: float | None
    tried_at: str
    verifier: int


class SubtitleStore:
    """Acceso a la base de estado de subtitulos (PostgreSQL o SQLite).

    Attributes:
        database: Base donde vive el estado.
    """

    def __init__(self, database: Database | Path):
        """Abre (o crea) las tablas en `database`.

        Args:
            database: Base a usar, o la ruta de un archivo SQLite (lo que
                usaban todos los llamadores antes de que existiera
                PostgreSQL, y siguen usando los tests).
        """
        self.database: Database = SqliteDatabase(database) if isinstance(database, Path) else database
        create_schema(self.database, _SCHEMA, _ADDED_COLUMNS)

    def get_probe(self, path: Path, size: int, mtime: float) -> MediaInfo | None:
        """Salida de ffprobe cacheada de `path`, si el archivo no cambio desde entonces.

        Args:
            path: Video.
            size: Tamaño actual.
            mtime: mtime actual.

        Returns:
            Los datos cacheados, o None si no hay o estan desactualizados.
        """
        with self.database.transaction() as conn:
            row = conn.execute(
                "SELECT info FROM probes WHERE path = ? AND size = ? AND mtime = ?", (str(path), size, mtime)
            ).fetchone()
        if row is None:
            return None
        data = json.loads(as_text(row[0]))
        return MediaInfo(
            duration=data["duration"],
            streams=tuple(StreamInfo(**stream) for stream in data["streams"]),
            format_title=data.get("format_title"),
        )

    def put_probe(self, path: Path, size: int, mtime: float, info: MediaInfo) -> None:
        """Cachea la salida de ffprobe de `path`.

        Args:
            path: Video.
            size: Tamaño actual.
            mtime: mtime actual.
            info: Datos a guardar.
        """
        with self.database.transaction() as conn:
            conn.execute(
                upsert_sql(self.database, "probes", ("path", "size", "mtime", "info"), ("path",)),
                (str(path), size, mtime, json.dumps(asdict(info))),
            )

    def get_detection(self, path: Path, size: int, mtime: float) -> SpanishDetection | None:
        """Deteccion de español cacheada de `path`, si el archivo no cambio desde entonces.

        Args:
            path: Video.
            size: Tamaño actual.
            mtime: mtime actual.

        Returns:
            La deteccion cacheada, o None.
        """
        with self.database.transaction() as conn:
            row = conn.execute(
                "SELECT tools, audio_languages, burned_language FROM detections"
                " WHERE path = ? AND size = ? AND mtime = ?",
                (str(path), size, mtime),
            ).fetchone()
        if row is None:
            return None
        return SpanishDetection(
            audio_languages={int(index): language for index, language in json.loads(as_text(row[1])).items()},
            burned_language=as_optional_text(row[2]),
            tools=frozenset(filter(None, as_text(row[0]).split(","))),
        )

    def put_detection(self, path: Path, size: int, mtime: float, detection: SpanishDetection) -> None:
        """Cachea la deteccion de español de `path`.

        Args:
            path: Video.
            size: Tamaño actual.
            mtime: mtime actual.
            detection: Resultado a guardar.
        """
        with self.database.transaction() as conn:
            conn.execute(
                upsert_sql(
                    self.database,
                    "detections",
                    ("path", "size", "mtime", "tools", "audio_languages", "burned_language"),
                    ("path",),
                ),
                (
                    str(path),
                    size,
                    mtime,
                    ",".join(sorted(detection.tools)),
                    json.dumps(detection.audio_languages),
                    detection.burned_language,
                ),
            )

    def get_video(self, path: Path) -> VideoRecord | None:
        """Estado guardado de `path`.

        Args:
            path: Video.

        Returns:
            El registro, o None si nunca se evaluo.
        """
        with self.database.transaction() as conn:
            row = conn.execute(f"SELECT {_VIDEO_COLUMNS} FROM videos WHERE path = ?", (str(path),)).fetchone()
        return _video(row) if row else None

    def put_video(self, record: VideoRecord) -> None:
        """Guarda (o reemplaza) el estado de un video, sellando `updated_at`.

        Args:
            record: Estado a guardar.
        """
        values = asdict(record) | {"updated_at": _now()}
        with self.database.transaction() as conn:
            conn.execute(upsert_sql(self.database, "videos", tuple(values), ("path",)), tuple(values.values()))

    def videos(self, statuses: Sequence[str] | None = None, path_prefix: str | None = None) -> list[VideoRecord]:
        """Lista estados guardados, opcionalmente filtrados.

        Args:
            statuses: Si se da, solo esos estados.
            path_prefix: Si se da, solo videos bajo esa ruta.

        Returns:
            Los registros, ordenados por ruta.
        """
        query = f"SELECT {_VIDEO_COLUMNS} FROM videos WHERE 1 = 1"
        params: list[str] = []
        if statuses:
            query += f" AND status IN ({', '.join('?' * len(statuses))})"
            params += list(statuses)
        if path_prefix:
            query += " AND path LIKE ? ESCAPE '\\'"
            params.append(_like_prefix(path_prefix))
        with self.database.transaction() as conn:
            return [_video(row) for row in conn.execute(query + " ORDER BY path", params)]

    def forget(self, path: Path) -> None:
        """Olvida un video que ya no esta: su estado, su ffprobe y su deteccion de español.

        Los intentos y los cambios se conservan (son historia, y si el video vuelve a
        aparecer los candidatos ya probados no se repiten).

        Args:
            path: Video.
        """
        with self.database.transaction() as conn:
            for table in ("videos", "probes", "detections"):
                conn.execute(f"DELETE FROM {table} WHERE path = ?", (str(path),))

    def summary(self) -> dict[str, int]:
        """Cantidad de videos por estado.

        Returns:
            Estado -> cantidad.
        """
        with self.database.transaction() as conn:
            rows = conn.execute("SELECT status, COUNT(*) FROM videos GROUP BY status ORDER BY status")
            return {as_text(status): as_int(count) for status, count in rows}

    def was_tried(self, video_path: Path, source: str, candidate_id: str, verifier: int) -> bool:
        """Indica si ese candidato ya se probo para ese video con la verificacion actual.

        Args:
            video_path: Video.
            source: Provider del candidato.
            candidate_id: Id del candidato.
            verifier: Version actual de la verificacion: un intento hecho con
                una anterior no cuenta (con la nueva puede verificar).

        Returns:
            True si ya hay un intento registrado con esa version o una posterior.
        """
        with self.database.transaction() as conn:
            row = conn.execute(
                # "sin_srt_utilizable" lo registraban versiones anteriores: no cuenta como probado
                "SELECT 1 FROM attempts WHERE video_path = ? AND source = ? AND candidate_id = ?"
                " AND verdict != 'sin_srt_utilizable' AND verifier >= ?",
                (str(video_path), source, candidate_id, verifier),
            ).fetchone()
        return row is not None

    def add_attempt(
        self, video_path: Path, source: str, candidate_id: str, verdict: str, score: float | None, verifier: int
    ) -> None:
        """Registra el resultado de probar un candidato.

        Args:
            video_path: Video.
            source: Provider del candidato.
            candidate_id: Id del candidato.
            verdict: Veredicto (ver `SyncVerdict`) o motivo de descarte.
            score: Puntaje de la verificacion, si la hubo.
            verifier: Version de la verificacion usada.
        """
        with self.database.transaction() as conn:
            conn.execute(
                upsert_sql(
                    self.database,
                    "attempts",
                    ("video_path", "source", "candidate_id", "verdict", "score", "tried_at", "verifier"),
                    ("video_path", "source", "candidate_id"),
                ),
                (str(video_path), source, candidate_id, verdict, score, _now(), verifier),
            )

    def cached_search(self, source: str, query: str, max_age: timedelta) -> list[SubtitleCandidate] | None:
        """Resultados cacheados de una busqueda, si no son mas viejos que `max_age`.

        Args:
            source: Provider.
            query: Texto buscado.
            max_age: Antiguedad maxima aceptada.

        Returns:
            Los candidatos, o None si no hay cache vigente.
        """
        with self.database.transaction() as conn:
            row = conn.execute(
                "SELECT results, fetched_at FROM searches WHERE source = ? AND query = ?", (source, query)
            ).fetchone()
        if row is None or datetime.fromisoformat(as_text(row[1])) < datetime.now(UTC) - max_age:
            return None
        return [SubtitleCandidate(**item) for item in json.loads(as_text(row[0]))]

    def put_search(self, source: str, query: str, results: Sequence[SubtitleCandidate]) -> None:
        """Cachea los resultados de una busqueda.

        Args:
            source: Provider.
            query: Texto buscado.
            results: Candidatos devueltos.
        """
        with self.database.transaction() as conn:
            conn.execute(
                upsert_sql(
                    self.database, "searches", ("source", "query", "results", "fetched_at"), ("source", "query")
                ),
                (source, query, json.dumps([asdict(result) for result in results]), _now()),
            )

    def log_action(
        self, video_path: Path, action: str, file: Path | None = None, backup: Path | None = None, detail: str = ""
    ) -> None:
        """Registra un cambio hecho en la biblioteca.

        Args:
            video_path: Video afectado.
            action: Que se hizo.
            file: Archivo escrito o movido.
            backup: Donde quedo la copia de respaldo.
            detail: Explicacion.
        """
        with self.database.transaction() as conn:
            conn.execute(
                "INSERT INTO actions (at, video_path, action, file, backup, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (_now(), str(video_path), action, str(file) if file else None, str(backup) if backup else None, detail),
            )

    def recent_actions(self, limit: int = 50) -> list[ActionRecord]:
        """Ultimos cambios hechos en la biblioteca, del mas nuevo al mas viejo.

        Args:
            limit: Cantidad maxima.

        Returns:
            Los cambios.
        """
        with self.database.transaction() as conn:
            rows = conn.execute(
                "SELECT at, video_path, action, file, backup, detail FROM actions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [_action(row) for row in rows]

    def attempts(self, video_path: Path) -> list[AttemptRecord]:
        """Candidatos probados para `video_path`, del mas nuevo al mas viejo.

        Args:
            video_path: Video.

        Returns:
            Los intentos.
        """
        with self.database.transaction() as conn:
            rows = conn.execute(
                "SELECT source, candidate_id, verdict, score, tried_at, verifier FROM attempts"
                " WHERE video_path = ? ORDER BY tried_at DESC",
                (str(video_path),),
            ).fetchall()
        return [
            AttemptRecord(
                source=as_text(row[0]),
                candidate_id=as_text(row[1]),
                verdict=as_text(row[2]),
                score=None if row[3] is None else as_float(row[3]),
                tried_at=as_text(row[4]),
                verifier=as_int(row[5]),
            )
            for row in rows
        ]

    def actions(self, video_path: Path) -> list[ActionRecord]:
        """Todos los cambios hechos sobre `video_path`, del mas nuevo al mas viejo.

        Args:
            video_path: Video.

        Returns:
            Los cambios.
        """
        with self.database.transaction() as conn:
            rows = conn.execute(
                "SELECT at, video_path, action, file, backup, detail FROM actions"
                " WHERE video_path = ? ORDER BY id DESC",
                (str(video_path),),
            ).fetchall()
        return [_action(row) for row in rows]

    def backups(self, video_path: Path) -> list[ActionRecord]:
        """Archivos de `video_path` que se mandaron al respaldo, del mas nuevo al mas viejo.

        Args:
            video_path: Video.

        Returns:
            Las acciones "respaldado" de ese video.
        """
        with self.database.transaction() as conn:
            rows = conn.execute(
                "SELECT at, video_path, action, file, backup, detail FROM actions"
                " WHERE video_path = ? AND action = 'respaldado' ORDER BY id DESC",
                (str(video_path),),
            ).fetchall()
        return [_action(row) for row in rows]


_VIDEO_COLUMNS = (
    "path, size, mtime, status, detail, subtitle_path, reference, score, updated_at, retry_after, sidecars, detected,"
    " verifier"
)
# (tabla, columna, definicion) agregadas despues de la primera version del esquema
_ADDED_COLUMNS = (
    ("videos", "detected", "TEXT NOT NULL DEFAULT ''"),
    ("videos", "verifier", "INTEGER NOT NULL DEFAULT 1"),
    ("attempts", "verifier", "INTEGER NOT NULL DEFAULT 1"),
)


def _video(row: Sequence[object]) -> VideoRecord:
    """Arma un `VideoRecord` con una fila de `_VIDEO_COLUMNS`, con sus tipos reales.

    Args:
        row: Fila leida de `videos`, en el orden de `_VIDEO_COLUMNS`.

    Returns:
        El registro.
    """
    return VideoRecord(
        path=as_text(row[0]),
        size=as_int(row[1]),
        mtime=as_float(row[2]),
        status=as_text(row[3]),
        detail=as_text(row[4]),
        subtitle_path=as_optional_text(row[5]),
        reference=as_optional_text(row[6]),
        score=None if row[7] is None else as_float(row[7]),
        updated_at=as_text(row[8]),
        retry_after=as_optional_text(row[9]),
        sidecars=as_text(row[10]),
        detected=as_text(row[11]),
        verifier=as_int(row[12]),
    )


def _action(row: Sequence[object]) -> ActionRecord:
    """Arma un `ActionRecord` con una fila `at, video_path, action, file, backup, detail`.

    Args:
        row: Fila leida de `actions`.

    Returns:
        El registro.
    """
    return ActionRecord(
        at=as_text(row[0]),
        video_path=as_text(row[1]),
        action=as_text(row[2]),
        file=as_optional_text(row[3]),
        backup=as_optional_text(row[4]),
        detail=as_text(row[5]),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _like_prefix(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"
