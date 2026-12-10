"""Registro de descargas: que se bajo, de donde, a donde, como va y como termino.

Cada descarga (una pelicula en partes, un episodio, un libro) es una fila de
`downloads` que se va actualizando mientras corre: parte actual, bytes, estado.
La escriben la CLI y el centro de mando, y el centro de mando la lee para mostrar
el historial y el progreso en vivo (ver `core/services/download_tracking.py`).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from misflix.infra.sql import Database, as_int, as_optional_text, as_text, create_schema

_SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads (
    id {id},
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    source TEXT NOT NULL,
    option_label TEXT NOT NULL DEFAULT '',
    urls TEXT NOT NULL DEFAULT '[]',
    destination TEXT NOT NULL DEFAULT '',
    final_path TEXT,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    part INTEGER NOT NULL DEFAULT 0,
    parts INTEGER NOT NULL DEFAULT 0,
    bytes_done {bigint} NOT NULL DEFAULT 0,
    bytes_total {bigint} NOT NULL DEFAULT 0,
    origin TEXT NOT NULL DEFAULT 'cli',
    pid INTEGER,
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS downloads_status ON downloads (status);
CREATE INDEX IF NOT EXISTS downloads_started ON downloads (started_at)
"""

# Estados de una descarga. Las dos primeras estan en curso; el resto, terminadas.
DOWNLOADING = "descargando"
EXTRACTING = "descomprimiendo"
COMPLETE = "completa"
FAILED = "fallida"
INTERRUPTED = "interrumpida"
CANCELLED = "cancelada"
ACTIVE_STATUSES = (DOWNLOADING, EXTRACTING)

# Columnas que se agregaron despues: la ficha de lo que se bajo (para mostrar su portada,
# año y sinopsis sin depender de que Jellyfin o Calibre ya lo hayan detectado).
_ADDED_COLUMNS = (
    ("downloads", "media_id", "TEXT NOT NULL DEFAULT ''"),
    ("downloads", "cover_url", "TEXT"),
    ("downloads", "year", "INTEGER"),
    ("downloads", "author", "TEXT"),
    ("downloads", "synopsis", "TEXT"),
)

_COLUMNS = (
    "id, kind, title, source, option_label, urls, destination, final_path, status, detail, part, parts,"
    " bytes_done, bytes_total, origin, pid, started_at, updated_at, finished_at,"
    " media_id, cover_url, year, author, synopsis"
)
_UPDATABLE = frozenset(
    {"status", "detail", "part", "parts", "bytes_done", "bytes_total", "final_path", "finished_at", "urls"}
)


@dataclass(frozen=True)
class DownloadRecord:
    """Una descarga registrada.

    Attributes:
        id: Identificador.
        kind: Tipo de contenido (`movie`, `series`, `book`).
        title: Que se bajo (titulo, o `Serie - SxxEyy` para un episodio).
        source: Repo de donde salio (`zona-leros`, `lectulandia`, `manual`).
        option_label: Opcion elegida (ej. "MEDIAFIRE (UHD 4K)").
        urls: Links que se bajaron, en orden de parte.
        destination: Carpeta donde se baja.
        final_path: Archivo final (el video o libro ya organizado), si termino bien.
        status: Estado (`descargando`, `descomprimiendo`, `completa`, `fallida`,
            `interrumpida`, `cancelada`).
        detail: Explicacion legible (el error, por ejemplo).
        part: Parte que se esta bajando (1-based); 0 antes de empezar.
        parts: Cantidad de partes.
        bytes_done: Bytes bajados de la parte actual.
        bytes_total: Tamaño de la parte actual (0 si el servidor no lo dijo).
        origin: Quien la lanzo (`cli` o `web`).
        pid: Proceso que la esta bajando (para notar una que quedo colgada).
        started_at: Inicio (ISO, UTC).
        updated_at: Ultima actualizacion (ISO, UTC).
        finished_at: Fin (ISO, UTC), o None si sigue en curso.
        media_id: Id del resultado en su repo ("" en los registros viejos).
        cover_url: Portada del resultado en su repo, si tenia.
        year: Año, si se sabia.
        author: Autor(es), si es un libro.
        synopsis: Sinopsis, si el repo la daba.
    """

    id: int
    kind: str
    title: str
    source: str
    option_label: str
    urls: tuple[str, ...]
    destination: str
    final_path: str | None
    status: str
    detail: str
    part: int
    parts: int
    bytes_done: int
    bytes_total: int
    origin: str
    pid: int | None
    started_at: str
    updated_at: str
    finished_at: str | None
    media_id: str = ""
    cover_url: str | None = None
    year: int | None = None
    author: str | None = None
    synopsis: str | None = None

    @property
    def active(self) -> bool:
        """True si la descarga sigue en curso."""
        return self.status in ACTIVE_STATUSES


class DownloadStore:
    """Acceso a la tabla `downloads`.

    Attributes:
        database: Base donde vive el registro.
    """

    def __init__(self, database: Database):
        """Crea la tabla si no existe.

        Args:
            database: Base a usar (ver `infra/sql.py`).
        """
        self.database = database
        create_schema(database, _SCHEMA, _ADDED_COLUMNS)

    def start(
        self,
        kind: str,
        title: str,
        source: str,
        option_label: str,
        urls: Sequence[str],
        destination: str,
        origin: str,
        pid: int | None,
        media_id: str = "",
        cover_url: str | None = None,
        year: int | None = None,
        author: str | None = None,
        synopsis: str | None = None,
    ) -> int:
        """Registra una descarga nueva, en estado `descargando`.

        Args:
            kind: Tipo de contenido.
            title: Que se baja.
            source: Repo de donde sale.
            option_label: Opcion elegida.
            urls: Links a bajar.
            destination: Carpeta destino.
            origin: Quien la lanza (`cli` o `web`).
            pid: Proceso que la baja.
            media_id: Id del resultado en su repo.
            cover_url: Portada del resultado, si tiene.
            year: Año, si se sabe.
            author: Autor(es), si es un libro.
            synopsis: Sinopsis, si el repo la da.

        Returns:
            El id de la descarga.
        """
        now = _now()
        with self.database.transaction() as conn:
            row = conn.execute(
                "INSERT INTO downloads (kind, title, source, option_label, urls, destination, status, origin, pid,"
                " parts, started_at, updated_at, media_id, cover_url, year, author, synopsis)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (
                    kind,
                    title,
                    source,
                    option_label,
                    json.dumps(list(urls)),
                    destination,
                    DOWNLOADING,
                    origin,
                    pid,
                    len(urls),
                    now,
                    now,
                    media_id,
                    cover_url,
                    year,
                    author,
                    synopsis,
                ),
            ).fetchone()
        if row is None:
            raise RuntimeError("la base no devolvio el id de la descarga nueva")
        return as_int(row[0])

    def update(self, download_id: int, **changes: str | int | None) -> None:
        """Actualiza campos de una descarga (y su `updated_at`).

        Args:
            download_id: Descarga a actualizar.
            **changes: Campos a cambiar: `status`, `detail`, `part`, `parts`,
                `bytes_done`, `bytes_total`, `final_path`, `finished_at`.

        Raises:
            ValueError: Si se pide cambiar un campo que no existe o no se
                puede cambiar.
        """
        unknown = set(changes) - _UPDATABLE
        if unknown:
            raise ValueError(f"campos que no se pueden actualizar: {sorted(unknown)}")
        fields = {**changes, "updated_at": _now()}
        assignments = ", ".join(f"{name} = ?" for name in fields)
        with self.database.transaction() as conn:
            conn.execute(f"UPDATE downloads SET {assignments} WHERE id = ?", (*fields.values(), download_id))

    def get(self, download_id: int) -> DownloadRecord | None:
        """Una descarga por id.

        Args:
            download_id: Descarga.

        Returns:
            El registro, o None si no existe.
        """
        with self.database.transaction() as conn:
            row = conn.execute(f"SELECT {_COLUMNS} FROM downloads WHERE id = ?", (download_id,)).fetchone()
        return _record(row) if row else None

    def recent(self, limit: int = 50, statuses: Sequence[str] | None = None) -> list[DownloadRecord]:
        """Las ultimas descargas, de la mas nueva a la mas vieja.

        Args:
            limit: Cantidad maxima.
            statuses: Si se da, solo esos estados.

        Returns:
            Los registros.
        """
        query = f"SELECT {_COLUMNS} FROM downloads"
        params: list[object] = []
        if statuses:
            query += f" WHERE status IN ({', '.join('?' * len(statuses))})"
            params += list(statuses)
        with self.database.transaction() as conn:
            rows = conn.execute(query + " ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
        return [_record(row) for row in rows]

    def active(self) -> list[DownloadRecord]:
        """Las descargas en curso.

        Returns:
            Los registros en `descargando` o `descomprimiendo`.
        """
        return self.recent(limit=100, statuses=ACTIVE_STATUSES)

    def counts(self) -> dict[str, int]:
        """Cantidad de descargas por estado.

        Returns:
            Estado -> cantidad.
        """
        with self.database.transaction() as conn:
            rows = conn.execute("SELECT status, COUNT(*) FROM downloads GROUP BY status ORDER BY status")
            return {as_text(status): as_int(count) for status, count in rows}


def now_iso() -> str:
    """Momento actual en el formato de la tabla (ISO, UTC, en segundos).

    Returns:
        La fecha.
    """
    return _now()


def _record(row: Sequence[object]) -> DownloadRecord:
    urls = json.loads(as_text(row[5]))
    return DownloadRecord(
        id=as_int(row[0]),
        kind=as_text(row[1]),
        title=as_text(row[2]),
        source=as_text(row[3]),
        option_label=as_text(row[4]),
        urls=tuple(str(url) for url in urls),
        destination=as_text(row[6]),
        final_path=as_optional_text(row[7]),
        status=as_text(row[8]),
        detail=as_text(row[9]),
        part=as_int(row[10]),
        parts=as_int(row[11]),
        bytes_done=as_int(row[12]),
        bytes_total=as_int(row[13]),
        origin=as_text(row[14]),
        pid=None if row[15] is None else as_int(row[15]),
        started_at=as_text(row[16]),
        updated_at=as_text(row[17]),
        finished_at=as_optional_text(row[18]),
        media_id=as_text(row[19]),
        cover_url=as_optional_text(row[20]),
        year=None if row[21] is None else as_int(row[21]),
        author=as_optional_text(row[22]),
        synopsis=as_optional_text(row[23]),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
