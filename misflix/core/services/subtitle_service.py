"""Subtitulos en español para la biblioteca: detectar que falta, verificar lo que hay, corregir y bajar.

Ver `docs/ARCHITECTURE.md` § subtitulos para el flujo completo y
`core/subtitles/` para la logica pura (sincronia, emparejamiento). Este
modulo solo orquesta: decide que hacer con cada video, compone las
utilidades de `infra/` (ffprobe/ffmpeg, extraccion de .zip/.rar, SQLite,
recorrido de la biblioteca) y le pide candidatos al `SubtitleProvider`.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path

from misflix.core.models import DownloadedFile, SubtitleCandidate
from misflix.core.ports import Database, SubtitleProvider, SubtitleProviderError
from misflix.core.subtitles.matching import (
    matches_episode,
    matches_movie,
    normalize,
    parse_episode_range,
    pick_subtitle_files,
    rank_candidates,
    release_profile,
)
from misflix.core.subtitles.media import (
    MediaInfo,
    has_spanish_audio,
    has_spanish_subtitle_track,
    pick_dialogue_audio,
    pick_reference_subtitle,
    release_says_spanish,
)
from misflix.core.subtitles.speech import LEVEL_STEP_SECONDS, detect_speech
from misflix.core.subtitles.srt import Cue, decode_subtitle, format_srt, parse_srt
from misflix.core.subtitles.sync import (
    VERIFIER_VERSION,
    ReferenceKind,
    SyncReport,
    SyncVerdict,
    apply_alignment,
    check_against_speech,
    check_against_subtitles,
)
from misflix.core.subtitles.text import detect_language, dialogue_cues, drop_credits
from misflix.infra.archives import ExtractionError, extract_subtitle_archive
from misflix.infra.cloudflare import CloudflareBlockedError
from misflix.infra.library import LibraryVideo, SidecarSubtitle, scan_library, sidecar_subtitles
from misflix.infra.media_probe import (
    MediaProbeError,
    available_audio_decoders,
    extract_reference,
    levels_from_bytes,
    levels_to_bytes,
    probe,
)
from misflix.infra.notify import notify
from misflix.infra.process_lock import exclusive_lock
from misflix.infra.spanish_detection import SpanishDetection, SpanishDetector
from misflix.infra.sql import open_database
from misflix.infra.subtitle_store import ActionRecord, AttemptRecord, SubtitleStore, VideoRecord

# Re-exportados para `cli/` (que no importa `infra/`, ver CLAUDE.md).
__all__ = [
    "ActionRecord",
    "AttemptRecord",
    "CloudflareBlockedError",
    "LibraryVideo",
    "RunSummary",
    "PreviewLine",
    "ReviewError",
    "SubtitleChoice",
    "SubtitlePreview",
    "SubtitleReview",
    "SubtitleService",
    "SubtitleStatus",
    "VideoRecord",
    "create_subtitle_service",
    "notify",
    "VideoReview",
    "forget_missing",
    "tag_spanish",
    "open_database",
    "open_review",
    "open_store",
]

_REFERENCE_CACHE_VERSION = 1
_MAX_CANDIDATES_PER_VIDEO = 6
_SEARCH_CACHE_AGE = timedelta(days=3)
_RETRY_NOT_FOUND = timedelta(days=7)
_RETRY_ERROR = timedelta(days=1)
# Si el repo no se pudo consultar (Cloudflare sin resolver, o `--no-download`),
# lo que faltaba bajar se reintenta pronto, no en una semana.
_RETRY_PENDING = timedelta(hours=1)
# Un subtitulo de referencia con menos de esto (lineas de dialogo por
# minuto) es una pista forzada o incompleta: no sirve para sincronizar.
_MIN_REFERENCE_LINES_PER_MINUTE = 2.0
_UNCERTAIN_SUFFIX = ".es.dudoso"
# Motivo con que se respalda un .srt que no corresponde al video (ver `_restore_backups`).
_WRONG_REASON = "no corresponde al video"


class SubtitleStatus(StrEnum):
    """Estado de un video respecto de sus subtitulos en español."""

    SPANISH_AUDIO = "audio_es"
    SPANISH_TRACK = "sub_es_incrustado"
    SPANISH_RELEASE = "release_es"
    SPANISH_BURNED = "subs_quemados"
    IN_SYNC = "ok"
    FIXED = "corregido"
    DOWNLOADED = "descargado"
    UNCERTAIN = "dudoso"
    NOT_FOUND = "no_encontrado"
    PENDING = "pendiente"
    NO_REFERENCE = "sin_referencia"
    ERROR = "error"


# Ya en español: no hace falta nada mas.
_ALREADY_SPANISH = {
    SubtitleStatus.SPANISH_AUDIO,
    SubtitleStatus.SPANISH_TRACK,
    SubtitleStatus.SPANISH_RELEASE,
    SubtitleStatus.SPANISH_BURNED,
}
# Estados terminales: no se reevaluan salvo que cambie el video o sus .srt.
_DONE = _ALREADY_SPANISH | {SubtitleStatus.IN_SYNC, SubtitleStatus.FIXED, SubtitleStatus.DOWNLOADED}
# Estados que dependen de la verificacion: se reevaluan apenas esta mejora
# (`VERIFIER_VERSION`), sin esperar el plazo de reintento.
_RECHECKED = {SubtitleStatus.UNCERTAIN, SubtitleStatus.NOT_FOUND}


@dataclass
class RunSummary:
    """Resultado de una pasada sobre la biblioteca.

    Attributes:
        scanned: Videos encontrados.
        processed: Videos evaluados en esta pasada.
        by_status: Cantidad de videos evaluados por estado resultante.
        aborted: Motivo si el repo de subtitulos quedo bloqueado (la pasada
            siguio sin descargas).
        busy: True si no se hizo nada porque habia otra pasada en curso.
        forgotten: Videos olvidados porque ya no estan en la biblioteca.
        tagged: Subtitulos renombrados a `<video>.es.srt` (no decian el idioma).
    """

    scanned: int = 0
    processed: int = 0
    by_status: Counter[str] = field(default_factory=Counter)
    aborted: str | None = None
    busy: bool = False
    forgotten: int = 0
    tagged: int = 0


@dataclass(frozen=True)
class _Reference:
    """Contra que verificar un subtitulo de un video concreto."""

    subtitles: tuple[Cue, ...] | None
    speech: tuple[tuple[float, float], ...] | None
    duration: float

    @property
    def available(self) -> bool:
        return bool(self.subtitles or self.speech)

    def check(self, cues: Sequence[Cue]) -> SyncReport | None:
        """Verifica `cues`: contra el subtitulo de referencia y, si no es concluyente, contra la voz.

        Como segunda opinion la voz solo puede confirmar: es la referencia mas
        debil (calibrado: contra la voz sola, el 14% de los subtitulos
        correctos da "no coincide"). Verificado en vivo: dejandola decidir
        "no coincide" sobre un dudoso del subtitulo, se mandaron al respaldo 48
        subtitulos correctos de House.
        """
        primary = check_against_subtitles(cues, self.subtitles) if self.subtitles else None
        if not self.speech or (primary is not None and primary.verdict != SyncVerdict.UNCERTAIN):
            return primary
        secondary = check_against_speech(cues, self.speech, self.duration)
        if primary is None or _verified(secondary):
            return secondary
        return primary


@dataclass(frozen=True)
class _Found:
    """Subtitulo bajado y ya escrito junto al video: el que verifico o, si ninguno, el mas probable como dudoso."""

    path: Path
    report: SyncReport
    source: str  # "subdivx #123", o "subdivx #123, subido como S06E02" si vino de un vecino


class SubtitleService:
    """Detecta, verifica, corrige y baja subtitulos en español para la biblioteca."""

    def __init__(
        self,
        provider: SubtitleProvider,
        store: SubtitleStore,
        cache_dir: Path,
        backup_dir: Path,
        log: Callable[[str], None] = lambda _: None,
        max_candidates: int = _MAX_CANDIDATES_PER_VIDEO,
        detector: SpanishDetector | None = None,
        lock_path: Path | None = None,
    ):
        """Inicializa el servicio.

        Args:
            provider: Repo de subtitulos donde buscar.
            store: Estado persistente.
            cache_dir: Cache de referencias extraidas y descargas.
            backup_dir: Donde mover los .srt reemplazados o descartados.
            log: Donde escribir el progreso (consola o journal).
            max_candidates: Candidatos nuevos a probar por video y pasada.
            detector: Detector de doblaje/subtitulos quemados (Whisper +
                Tesseract); sin el, solo se miran los metadatos.
            lock_path: Candado de "una pasada a la vez" (ver `run`). Por
                defecto, `subs.lock` junto a `backup_dir`, es decir en la
                carpeta de estado: antes salia de la ruta del SQLite, que con
                PostgreSQL no existe.
        """
        self.provider = provider
        self.store = store
        self.cache_dir = cache_dir
        self.backup_dir = backup_dir
        self.log = log
        self.max_candidates = max_candidates
        self.detector = detector
        self.lock_path = lock_path or backup_dir.with_name("subs.lock")
        self._tools: frozenset[str] = detector.tools if detector else frozenset()
        self._run_stamp = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")

    def run(
        self,
        movies_dir: Path,
        series_dir: Path,
        path_prefix: Path | None = None,
        force: bool = False,
        download: bool = True,
        on_progress: Callable[[int, int, LibraryVideo], None] | None = None,
        on_result: Callable[[LibraryVideo, VideoRecord | None, VideoRecord], None] | None = None,
    ) -> RunSummary:
        """Hace una pasada sobre la biblioteca (o la parte bajo `path_prefix`).

        Solo procesa los videos que lo necesitan (ver `needs_work`), del mas
        nuevo al mas viejo, asi lo recien bajado tiene subtitulos primero.
        Si subdivx queda bloqueado por Cloudflare (el usuario no resolvio la
        verificacion a tiempo), el resto de la pasada sigue sin descargas:
        lo que faltaba bajar queda `pendiente` y se reintenta en una hora.

        Args:
            movies_dir: Carpeta de peliculas.
            series_dir: Carpeta de series.
            path_prefix: Si se da, solo videos bajo esta ruta.
            force: Reevaluar aunque el estado guardado diga que esta listo.
            download: Si es False, solo verifica/corrige lo que ya hay.
            on_progress: Callback `(indice, total, video)` antes de cada video.
            on_result: Callback `(video, antes, despues)` al terminar cada
                video: el estado guardado antes de evaluarlo (None si nunca
                se habia evaluado, o sea, es nuevo en la biblioteca) y el
                resultante. No se llama si el video fallo con un error
                inesperado.

        Returns:
            El resumen de la pasada (`aborted` dice si el repo quedo bloqueado;
            `busy`, si no se hizo nada porque habia otra pasada en curso).
        """
        with exclusive_lock(self.lock_path) as acquired:
            if not acquired:
                return RunSummary(busy=True)
            return self._run(movies_dir, series_dir, path_prefix, force, download, on_progress, on_result)

    def _run(
        self,
        movies_dir: Path,
        series_dir: Path,
        path_prefix: Path | None,
        force: bool,
        download: bool,
        on_progress: Callable[[int, int, LibraryVideo], None] | None,
        on_result: Callable[[LibraryVideo, VideoRecord | None, VideoRecord], None] | None,
    ) -> RunSummary:
        self._run_stamp = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")
        # se recalcula por pasada: el daemon corre dias y el usuario puede
        # instalar Whisper/Tesseract en el medio
        self._tools = self.detector.tools if self.detector else frozenset()
        missing = {"voz": "whisper-cpp", "ocr": "tesseract + tesseract-langpack-spa"}
        for tool, package in missing.items():
            if tool not in self._tools:
                self.log(f"aviso: sin {package} no se detectan doblajes/subtitulos quemados ({tool})")
        videos = scan_library(movies_dir, series_dir)
        forgotten = 0
        if path_prefix is None:
            forgotten = forget_missing(
                self.store, [movies_dir, series_dir], {v.path for v in videos}, self.backup_dir / self._run_stamp
            )
            if forgotten:
                self.log(f"se olvidaron {forgotten} videos que ya no están en la biblioteca")
        if path_prefix is not None:
            videos = [v for v in videos if v.path == path_prefix or path_prefix in v.path.parents]
        scanned = {v.path for v in videos}
        tagged = sum(
            1 for record in self.store.videos() if Path(record.path) in scanned and tag_spanish(self.store, record)
        )
        if tagged:
            self.log(f"se renombraron {tagged} subtítulos a .es.srt (no decían el idioma)")
        summary = RunSummary(scanned=len(videos), forgotten=forgotten, tagged=tagged)
        pending = [video for video in videos if force or self.needs_work(video)]
        pending.sort(key=_mtime, reverse=True)
        for index, video in enumerate(pending, start=1):
            if on_progress:
                on_progress(index, len(pending), video)
            previous = self.store.get_video(video.path)
            try:
                record = self.process(video, download=download)
            except CloudflareBlockedError as exc:
                # Sin repo no se puede bajar nada, pero verificar/corregir lo
                # que ya hay no necesita red: se sigue sin descargas.
                summary.aborted = str(exc)
                download = False
                record = self.process(video, download=False)
            except FileNotFoundError:
                continue  # se borro/movio durante la pasada
            except Exception as exc:  # un video roto no puede tirar abajo el daemon
                self.log(f"{'error':>18}  {video.path.name}  error inesperado: {exc!r}")
                summary.by_status[SubtitleStatus.ERROR] += 1
                continue
            summary.processed += 1
            summary.by_status[record.status] += 1
            if on_result:
                on_result(video, previous, record)
        return summary

    def needs_work(self, video: LibraryVideo) -> bool:
        """Indica si `video` tiene que (re)evaluarse.

        Args:
            video: Video de la biblioteca.

        Returns:
            True si nunca se evaluo, si el archivo o sus .srt cambiaron, o si
            su estado admite reintento y ya paso el plazo.
        """
        record = self.store.get_video(video.path)
        if record is None:
            return True
        try:
            stat = video.path.stat()
        except OSError:
            return False
        if (record.size, record.mtime) != (stat.st_size, stat.st_mtime):
            return True
        if record.sidecars != _sidecar_signature(video.path):
            return True
        if record.status not in _ALREADY_SPANISH and not self._tools <= _tools_of(record):
            return True  # se instalo una deteccion que no se corrio cuando se evaluo
        if record.status in _DONE:
            return False
        if record.status in _RECHECKED and record.verifier < VERIFIER_VERSION:
            return True  # la verificacion mejoro desde que se evaluo
        return record.retry_after is None or datetime.fromisoformat(record.retry_after) <= datetime.now(UTC)

    def process(self, video: LibraryVideo, download: bool = True) -> VideoRecord:
        """Evalua un video y deja sus subtitulos en español en el mejor estado posible.

        Args:
            video: Video de la biblioteca.
            download: Si es False, no busca en el repo (solo verifica/corrige).

        Returns:
            El estado resultante (tambien guardado en la base).

        Raises:
            CloudflareBlockedError: Si el repo de subtitulos quedo bloqueado.
        """
        stat = video.path.stat()
        base = VideoRecord(path=str(video.path), size=stat.st_size, mtime=stat.st_mtime, status="")
        try:
            record = self._process(video, base, download)
        except SubtitleProviderError as exc:
            record = _with(base, SubtitleStatus.PENDING, str(exc)[:300], retry=_RETRY_PENDING)
        except (MediaProbeError, ExtractionError, OSError, ValueError) as exc:
            record = _with(base, SubtitleStatus.ERROR, str(exc)[:300], retry=_RETRY_ERROR)
        record = replace(
            record,
            sidecars=_sidecar_signature(video.path),
            detected=",".join(sorted(self._tools)),
            verifier=VERIFIER_VERSION,
        )
        self.store.put_video(record)
        self.log(f"{record.status:>18}  {video.path.name}  {record.detail}")
        return record

    def sync_file(self, video_path: Path, subtitle_path: Path) -> tuple[SyncReport | None, Path | None]:
        """Verifica y, si hace falta, sincroniza un .srt puntual contra su video.

        Pensado para el comando manual `misflix subs sync`: el resultado se
        escribe como `<video>.es.srt` (respaldando lo que hubiera ahi).

        Args:
            video_path: Video.
            subtitle_path: Subtitulo a verificar/sincronizar.

        Returns:
            El reporte de sincronia (None si no hay contra que verificar) y
            el archivo escrito (None si no se escribio nada).
        """
        stat = video_path.stat()
        info = self._probe(video_path, stat.st_size, stat.st_mtime)
        reference = self._reference(video_path, info, stat.st_size, stat.st_mtime)
        cues = _read_cues(subtitle_path)
        report = reference.check(cues) if reference.available else None
        if report is None or not _verified(report):
            return report, None
        fixed = apply_alignment(cues, report) if report.verdict == SyncVerdict.FIXABLE else drop_credits(cues)
        written = self._write(video_path, fixed, f"sincronizado a mano desde {subtitle_path.name}")
        return report, written

    # --- flujo de un video -------------------------------------------------

    def _process(self, video: LibraryVideo, base: VideoRecord, download: bool) -> VideoRecord:
        info = self._probe(video.path, base.size, base.mtime)
        if has_spanish_audio(info):
            return _with(base, SubtitleStatus.SPANISH_AUDIO, "tiene doblaje en español")
        if has_spanish_subtitle_track(info):
            return _with(base, SubtitleStatus.SPANISH_TRACK, "trae subtitulos en español incrustados")
        if release_says_spanish(video.path.name):
            return _with(base, SubtitleStatus.SPANISH_RELEASE, "el nombre del archivo indica español")
        detection = self._detect_spanish(video.path, base.size, base.mtime, info)
        if detection is not None and detection.spanish_audio:
            return _with(base, SubtitleStatus.SPANISH_AUDIO, "doblaje en español detectado al escuchar el audio")
        if detection is not None and detection.burned_language == "es":
            return _with(base, SubtitleStatus.SPANISH_BURNED, "subtitulos en español quemados en la imagen")

        reference = self._reference(video.path, info, base.size, base.mtime)
        if not reference.available:
            return _with(base, SubtitleStatus.NO_REFERENCE, "sin subtitulo ni audio para verificar", _RETRY_NOT_FOUND)

        existing = self._review_existing(video, reference)
        good = [item for item in existing if _verified(item[1])]
        restored: list[Path] = []
        if not good:
            restored = self._restore_backups(video, reference)
            if restored:
                existing = self._review_existing(video, reference)
                good = [item for item in existing if _verified(item[1])]
        if good:
            path, report = max(good, key=lambda item: item[1].score)
            status = SubtitleStatus.IN_SYNC if report.verdict == SyncVerdict.IN_SYNC else SubtitleStatus.FIXED
            detail = "el subtitulo existente esta bien" if status == SubtitleStatus.IN_SYNC else "se resincronizo"
            if restored:  # antes no habia ninguno bueno: es uno de los restaurados
                detail = "se restauro un subtitulo que se habia descartado por error"
            return _with(base, status, detail, subtitle=path, report=report)

        # lo que queda junto al video sin verificar (dudoso, o "no coincide" segun la voz sola)
        uncertain = [item for item in existing if not _verified(item[1])]
        if not download:
            if uncertain:
                path, report = uncertain[0]
                detail = "verificacion no concluyente"
                return _with(base, SubtitleStatus.UNCERTAIN, detail, _RETRY_NOT_FOUND, path, report)
            return _with(base, SubtitleStatus.PENDING, "falta bajar un subtitulo", _RETRY_PENDING)

        found, offered = self._download_best(video, info, reference)
        if found is not None and _verified(found.report):
            for path, _ in existing:  # los dudosos que habia: ya hay uno verificado
                if path.exists() and path != found.path:
                    self._backup(video.path, path, "reemplazado por uno verificado")
            return _with(base, SubtitleStatus.DOWNLOADED, found.source, None, found.path, found.report)
        if found is not None:  # ninguno verifico: quedo el mas probable, marcado como dudoso
            detail = f"ningun candidato verifico; el mas probable ({found.source}) quedo como dudoso"
            return _with(base, SubtitleStatus.UNCERTAIN, detail, _RETRY_NOT_FOUND, found.path, found.report)

        if uncertain:
            path, report = uncertain[0]
            return _with(base, SubtitleStatus.UNCERTAIN, "verificacion no concluyente", _RETRY_NOT_FOUND, path, report)
        if offered == 0:
            what = "este episodio" if video.kind == "episode" else "esta pelicula"
            detail = f"{self.provider.name} no tiene subtitulos de {what}"
        elif offered == 1:
            detail = "el unico candidato no verifico"
        else:
            detail = f"ninguno de los {offered} candidatos verifico"
        return _with(base, SubtitleStatus.NOT_FOUND, detail, _RETRY_NOT_FOUND)

    def _review_existing(self, video: LibraryVideo, reference: _Reference) -> list[tuple[Path, SyncReport]]:
        """Verifica cada .srt en español que ya esta junto al video y actua segun el veredicto.

        Bien sincronizado: se deja. Desfasado: se corrige en el mismo archivo
        (respaldando el original). De otro episodio/serie segun el subtitulo
        de referencia: se mueve al respaldo. Dudoso, o "no coincide" segun la
        voz sola (no alcanza para sacar un archivo de la biblioteca): se deja
        como esta. Un `.es.dudoso.srt` que ahora verifica pasa a ser el
        `.es.srt` del video.
        """
        reviewed: list[tuple[Path, SyncReport]] = []
        for sidecar in self._spanish_sidecars(video.path):
            cues = _read_cues(sidecar.path)
            report = reference.check(cues)
            if report is None:
                continue
            if report.verdict == SyncVerdict.FIXABLE:
                fixed = apply_alignment(cues, report)
                self._backup(video.path, sidecar.path, "original antes de resincronizar")
                _write_srt(sidecar.path, fixed)
                self.store.log_action(video.path, "resincronizado", sidecar.path, detail=_describe(report))
            elif _conclusively_wrong(report):
                self._backup(video.path, sidecar.path, f"{_WRONG_REASON} ({_describe(report)})")
                continue
            path = sidecar.path
            if _verified(report):
                path = self._confirm_uncertain(video.path, path, report)
            reviewed.append((path, report))
        return reviewed

    def _restore_backups(self, video: LibraryVideo, reference: _Reference) -> list[Path]:
        """Devuelve a su lugar los .srt descartados por "no corresponder" que la verificacion actual no descartaria.

        Verificado en vivo: con la version 1 de la verificacion, la voz
        mandaba al respaldo subtitulos correctos (ver `_Reference.check`).
        Solo se restaura donde el archivo original no fue reemplazado; el
        restaurado se revisa despues como cualquier .srt existente.

        Returns:
            Los archivos restaurados.
        """
        restored = []
        for action in self.store.backups(video.path):
            if not action.detail.startswith(_WRONG_REASON) or action.file is None or action.backup is None:
                continue
            original, backup = Path(action.file), Path(action.backup)
            if original.exists() or not backup.exists():
                continue
            report = reference.check(_read_cues(backup))
            if report is None or _conclusively_wrong(report):
                continue
            shutil.copy2(backup, original)
            detail = f"descartado por error ({_describe(report)})"
            self.store.log_action(video.path, "restaurado", original, backup, detail)
            restored.append(original)
        return restored

    def _confirm_uncertain(self, video_path: Path, path: Path, report: SyncReport) -> Path:
        """Renombra a `<video>.es.srt` el `.es.dudoso.srt` que escribio una pasada anterior, si ahora verifico."""
        uncertain = video_path.with_name(f"{video_path.stem}{_UNCERTAIN_SUFFIX}.srt")
        confirmed = video_path.with_name(f"{video_path.stem}.es.srt")
        if path != uncertain or confirmed.exists():
            return path
        path.rename(confirmed)
        self.store.log_action(video_path, "confirmado", confirmed, detail=f"era {path.name} ({_describe(report)})")
        return confirmed

    def _download_best(self, video: LibraryVideo, info: MediaInfo, reference: _Reference) -> tuple[_Found | None, int]:
        """Prueba candidatos del repo en orden hasta que uno verifique y lo escribe.

        Primero los del episodio exacto y, si ninguno verifica, los de los
        episodios vecinos: la numeracion de la biblioteca (la de TVDB) y la de
        los subtitulos (la de la emision) se corren en uno cuando un episodio
        doble cuenta como uno en una y como dos en la otra. Verificado en vivo:
        en House T6 "Broken" es E01+E02 en la biblioteca y un solo E01 en
        subdivx, asi que el "S06E03" de subdivx es "The Tyrant" y el E03 local
        es "Epic Fail". El verificador descarta los vecinos que no son.

        Returns:
            Lo escrito (None si nada): el primero que verifico o, si ninguno
            verifico y el video no tiene nada en español, el mas probable
            como `.es.dudoso.srt`; y cuantos candidatos ofrecio el repo para
            el episodio exacto (o la pelicula).
        """
        best_uncertain: tuple[float, list[Cue], SyncReport, SubtitleCandidate] | None = None
        offered = 0
        for episode in _episodes_to_try(video):
            candidates = self._candidates(video, info, episode)
            numbered_as = None
            if episode != video.episode and video.season is not None and episode is not None:
                numbered_as = _episode_code(video.season, episode)
            else:
                offered = len(candidates)
            tried = 0
            for candidate in candidates:
                if tried >= self.max_candidates:
                    break
                # un pack se prueba una vez por numeracion: de el sale otro .srt
                key = f"{candidate.id}@{numbered_as}" if numbered_as else candidate.id
                if self.store.was_tried(video.path, candidate.source, key, VERIFIER_VERSION):
                    continue
                tried += 1
                try:
                    outcome = self._try_candidate(video, candidate, reference, episode)
                except SubtitleProviderError as exc:
                    # no se registra como probado: puede ser pasajero (verificado en vivo:
                    # 404 durante una actualizacion del sitio)
                    self.log(f"  no se pudo bajar {candidate.source} #{candidate.id}: {exc}")
                    continue
                if outcome is None:
                    # no se registra como probado: el archivo queda en cache y una
                    # version mejor de `pick_subtitle_files` puede encontrarle el .srt
                    self.log(f"  {candidate.source} #{candidate.id}: no se encontro el .srt del video adentro")
                    continue
                cues, report = outcome
                self.store.add_attempt(
                    video.path, candidate.source, key, report.verdict, report.score, VERIFIER_VERSION
                )
                if _verified(report):
                    fixed = (
                        apply_alignment(cues, report) if report.verdict == SyncVerdict.FIXABLE else drop_credits(cues)
                    )
                    source = f"{candidate.source} #{candidate.id}"
                    if numbered_as:
                        source += f", subido como {numbered_as}"
                    written = self._write(video.path, fixed, f"{source} ({_describe(report)})")
                    return _Found(written, report, source), offered
                if report.verdict == SyncVerdict.UNCERTAIN and (
                    best_uncertain is None or report.score > best_uncertain[0]
                ):
                    best_uncertain = (report.score, cues, report, candidate)

        if best_uncertain is not None and not self._spanish_sidecars(video.path):
            # Mejor algo para probar que nada: queda marcado en el nombre y en el estado.
            _, cues, report, candidate = best_uncertain
            fixed = _uncertain_cues(cues, report)
            if fixed:
                source = f"{candidate.source} #{candidate.id}"
                written = self._write(video.path, fixed, f"dudoso: {source}", suffix=_UNCERTAIN_SUFFIX)
                return _Found(written, report, source), offered
        return None, offered

    def _try_candidate(
        self, video: LibraryVideo, candidate: SubtitleCandidate, reference: _Reference, episode: int | None
    ) -> tuple[list[Cue], SyncReport] | None:
        """Baja un candidato, elige el/los .srt en español para `episode` y devuelve el mejor verificado."""
        downloaded = self._download(candidate)
        with tempfile.TemporaryDirectory(prefix="misflix-subs-") as tmp:
            try:
                files = extract_subtitle_archive(downloaded.filename, downloaded.content, Path(tmp) / "x")
            except ExtractionError as exc:
                self.log(f"  no se pudo extraer {candidate.source} #{candidate.id}: {exc}")
                return None
            root = Path(tmp) / "x"
            names = [str(path.relative_to(root)) for path in files]
            chosen = pick_subtitle_files(names, video.season, episode, parse_episode_range(candidate.title))
            best: tuple[list[Cue], SyncReport] | None = None
            for name in chosen:
                cues = _read_cues(root / name)
                if detect_language(cues) not in ("es", None):
                    continue
                report = reference.check(cues)
                if report is not None and (best is None or _rank(report) > _rank(best[1])):
                    best = (cues, report)
            return best

    def _candidates(self, video: LibraryVideo, info: MediaInfo, episode: int | None) -> list[SubtitleCandidate]:
        found: dict[tuple[str, str], SubtitleCandidate] = {}
        for query in _queries(video, episode):
            for candidate in self._search(query):
                if video.kind == "episode" and video.season is not None and episode is not None:
                    ok = matches_episode(candidate, video.titles, video.season, episode) is not None
                else:
                    ok = matches_movie(candidate, video.titles, video.year, video.imdb_id)
                if ok:
                    found.setdefault((candidate.source, candidate.id), candidate)
        profile = release_profile(video.path.name, info.format_title or "")
        return rank_candidates(list(found.values()), profile, info.duration or None)

    def _search(self, query: str) -> list[SubtitleCandidate]:
        cached = self.store.cached_search(self.provider.name, query, _SEARCH_CACHE_AGE)
        if cached is not None:
            return cached
        results = self.provider.search(query)
        self.store.put_search(self.provider.name, query, results)
        return results

    def _download(self, candidate: SubtitleCandidate) -> DownloadedFile:
        """Baja un candidato, cacheando el archivo: un pack de temporada se usa para todos sus episodios."""
        folder = self.cache_dir / "descargas"
        data_path = folder / f"{candidate.source}-{candidate.id}.bin"
        name_path = folder / f"{candidate.source}-{candidate.id}.name"
        if data_path.exists() and name_path.exists():
            return DownloadedFile(filename=name_path.read_text(), content=data_path.read_bytes())
        downloaded = self.provider.download(candidate)
        folder.mkdir(parents=True, exist_ok=True)
        data_path.write_bytes(downloaded.content)
        name_path.write_text(downloaded.filename)
        return downloaded

    # --- referencias y ffprobe (cacheados) ----------------------------------

    def _detect_spanish(self, path: Path, size: int, mtime: float, info: MediaInfo) -> SpanishDetection | None:
        """Escucha el audio y lee la imagen (cacheado; solo si hay herramientas para hacerlo)."""
        if self.detector is None or not self._tools:
            return None
        cached = self.store.get_detection(path, size, mtime)
        if cached is not None and self._tools <= cached.tools:
            return cached
        self.log(f"  escuchando el audio y leyendo subtitulos quemados de {path.name}...")
        detection = self.detector.detect(path, info)
        self.store.put_detection(path, size, mtime, detection)
        return detection

    def _probe(self, path: Path, size: int, mtime: float) -> MediaInfo:
        cached = self.store.get_probe(path, size, mtime)
        if cached is not None:
            return cached
        info = probe(path)
        self.store.put_probe(path, size, mtime, info)
        return info

    def _reference(self, path: Path, info: MediaInfo, size: int, mtime: float) -> _Reference:
        """Subtitulo de referencia y voz del video, extraidos una sola vez y cacheados."""
        folder = _reference_folder(self.cache_dir, path)
        meta_path = folder / "meta.json"
        expected = {"version": _REFERENCE_CACHE_VERSION, "size": size, "mtime": mtime}
        try:
            cached = json.loads(meta_path.read_text()) == expected
        except OSError, ValueError:
            cached = False

        if not cached:
            subtitle_stream = pick_reference_subtitle(info)
            audio_stream = pick_dialogue_audio(info, available_audio_decoders() or None)
            folder.mkdir(parents=True, exist_ok=True)
            for stale in folder.iterdir():
                stale.unlink()
            if subtitle_stream is not None or audio_stream is not None:
                self.log(f"  leyendo referencia de {path.name} (puede tardar ~1 min)...")
                try:
                    extracted = extract_reference(path, subtitle_stream, audio_stream, folder)
                except MediaProbeError:
                    if subtitle_stream is None or audio_stream is None:
                        raise
                    # el audio no se pudo decodificar: alcanza con el subtitulo
                    self.log("  el audio no se pudo leer; se usa solo el subtitulo de referencia")
                    extracted = extract_reference(path, subtitle_stream, None, folder)
                (folder / "niveles.txt").unlink(missing_ok=True)
                if extracted.subtitle_text:
                    (folder / "referencia.srt").write_text(extracted.subtitle_text, encoding="utf-8")
                else:
                    (folder / "referencia.srt").unlink(missing_ok=True)
                (folder / "niveles.bin").write_bytes(levels_to_bytes(extracted.levels_db))
            meta_path.write_text(json.dumps(expected))

        return _load_reference(folder, info.duration)

    # --- archivos -----------------------------------------------------------

    def _spanish_sidecars(self, video_path: Path) -> list[SidecarSubtitle]:
        spanish = []
        for sidecar in sidecar_subtitles(video_path):
            language = sidecar.language
            if language is None:
                try:
                    language = detect_language(_read_cues(sidecar.path))
                except OSError:
                    continue
            if language == "es":
                spanish.append(sidecar)
        return spanish

    def _write(self, video_path: Path, cues: Sequence[Cue], detail: str, suffix: str = ".es") -> Path:
        target = video_path.with_name(f"{video_path.stem}{suffix}.srt")
        if target.exists():
            self._backup(video_path, target, "reemplazado")
        _write_srt(target, cues)
        self.store.log_action(video_path, "escrito", target, detail=detail)
        return target

    def _backup(self, video_path: Path, file: Path, reason: str) -> Path:
        return _move_to_backup(self.store, self.backup_dir / self._run_stamp, video_path, file, reason)


def create_subtitle_service(
    provider: SubtitleProvider,
    state_dir: Path,
    cache_dir: Path,
    log: Callable[[str], None] = lambda _: None,
    database: Database | None = None,
) -> SubtitleService:
    """Arma un `SubtitleService` con la base y carpetas por defecto bajo `state_dir`/`cache_dir`.

    Args:
        provider: Repo de subtitulos.
        state_dir: Carpeta de estado (`~/.local/state/misflix`): respaldos y
            candado de la pasada, y el SQLite si no hay otra base.
        cache_dir: Carpeta de cache (`~/.cache/misflix`).
        log: Donde escribir el progreso.
        database: Base a usar (ver `open_database`). Por defecto, el SQLite
            de `state_dir`.

    Returns:
        El servicio listo para usar.
    """
    store = SubtitleStore(database or open_database(None, state_dir))
    detector = SpanishDetector(cache_dir / "subs", log)
    return SubtitleService(
        provider,
        store,
        cache_dir / "subs",
        state_dir / "subs-respaldo",
        log,
        detector=detector,
        lock_path=state_dir / "subs.lock",
    )


def open_store(state_dir: Path, database: Database | None = None) -> SubtitleStore:
    """Abre la base de estado sin armar el servicio (para `misflix subs status`).

    Args:
        state_dir: Carpeta de estado (el SQLite, si no hay otra base).
        database: Base a usar (ver `open_database`). Por defecto, el SQLite
            de `state_dir`.

    Returns:
        La base.
    """
    return SubtitleStore(database or open_database(None, state_dir))


class ReviewError(Exception):
    """No se puede hacer esa revision (el video no esta, no hay dudoso, hay una pasada en curso...)."""


@dataclass(frozen=True)
class VideoReview:
    """Todo lo que se sabe de los subtitulos de un video, para que el usuario decida.

    Attributes:
        record: Estado guardado.
        attempts: Candidatos probados, del mas nuevo al mas viejo.
        actions: Cambios hechos sobre el video, del mas nuevo al mas viejo.
        uncertain_file: El `<video>.es.dudoso.srt`, si existe.
        subtitle_file: El `<video>.es.srt`, si existe.
        restorable: Respaldos que se pueden devolver a su lugar (la copia existe
            y el original no).
    """

    record: VideoRecord
    attempts: list[AttemptRecord]
    actions: list[ActionRecord]
    uncertain_file: Path | None
    subtitle_file: Path | None
    restorable: list[ActionRecord]

    @property
    def can_retry(self) -> bool:
        """True si el video admite volver a buscarse (no esta resuelto)."""
        return self.record.status not in {status.value for status in _DONE}


@dataclass(frozen=True)
class PreviewLine:
    """Una linea del subtitulo, con lo que dice la referencia en ese mismo momento.

    Attributes:
        at: Segundo del video en que aparece.
        text: Texto del subtitulo.
        reference: Linea de la referencia mas cercana (a ±4 s), si hay subtitulo de referencia.
        speech: Si en ese momento hay voz en el audio (None si no se sabe).
    """

    at: float
    text: str
    reference: str | None
    speech: bool | None


@dataclass(frozen=True)
class SubtitlePreview:
    """Una muestra del subtitulo de un video y lo que dice la verificacion, para decidir.

    Attributes:
        file: El subtitulo mostrado (el dudoso si hay, si no el `.es.srt`), o None.
        lines: Lineas repartidas a lo largo del video.
        verdict: Veredicto contra la referencia guardada (`sincronizado`, `corregible`,
            `dudoso`, `no_coincide`), o None si no hay referencia.
        reference: Contra que se verifico (`subtitulos` o `audio`).
        score: Puntaje de la verificacion.
        offset: Desfase tipico en segundos (mediana), si se pudo alinear.
        ratio: Factor de escala de tiempos (1.0 si no hace falta).
        cuts: Cortes de la alineacion (cambios de desfase a lo largo del video).
        advice: Que conviene hacer, en una frase.
        can_adjust: True si hay un ajuste de tiempos seguro para aplicar.
        key: Que opcion se mostro (ver `SubtitleReview.choices`).
        label: Nombre de esa opcion.
    """

    file: Path | None
    lines: list[PreviewLine]
    verdict: str | None
    reference: str | None
    score: float | None
    offset: float | None
    ratio: float | None
    cuts: int
    advice: str
    can_adjust: bool
    key: str = ""
    label: str = ""


@dataclass(frozen=True)
class SubtitleChoice:
    """Un subtitulo que se puede ver y elegir para un video.

    Attributes:
        key: Como pedirlo: `dudoso`, `es`, `junto:<archivo>` (un .srt al lado del video)
            o `candidato:<repo>:<id>` (un candidato ya probado y guardado en la cache).
        label: Nombre para mostrar.
        verdict: Lo que dijo la verificacion, si se probo.
        score: Su puntaje, si se probo.
    """

    key: str
    label: str
    verdict: str | None = None
    score: float | None = None


class SubtitleReview:
    """Decisiones a mano sobre los subtitulos de un video: aceptar, rechazar, reintentar, restaurar.

    Cada decision toma el mismo candado que una pasada (`SubtitleService.run`), asi que
    nunca pisa un .srt que el servicio de fondo este moviendo; si hay una pasada en
    curso, avisa en vez de esperar. Solo actua sobre videos que ya estan en la base:
    una ruta cualquiera no sirve.
    """

    def __init__(self, store: SubtitleStore, backup_dir: Path, lock_path: Path, cache_dir: Path | None = None):
        """Inicializa la revision.

        Args:
            store: Estado persistente.
            backup_dir: Donde mover los .srt rechazados o reemplazados.
            lock_path: Candado de las pasadas.
            cache_dir: Cache de subtitulos (`~/.cache/misflix/subs`), donde estan las
                referencias ya extraidas; sin ella no hay vista previa contra la referencia.
        """
        self.store = store
        self.backup_dir = backup_dir
        self.lock_path = lock_path
        self.cache_dir = cache_dir

    def choices(self, video_path: Path) -> list[SubtitleChoice]:
        """Los subtitulos en español que hay para un video: al lado y entre los candidatos probados.

        Primero los archivos al lado del video (el dudoso, el `.es.srt` y otros .srt en
        español); despues los candidatos que se probaron y siguen en la cache, del mejor
        puntaje al peor. Los que ya se sabe que no corresponden van al final.

        Args:
            video_path: Video.

        Returns:
            Las opciones.

        Raises:
            ReviewError: Si el video no esta en la base.
        """
        self._record(video_path)
        found: list[SubtitleChoice] = []
        uncertain, confirmed = _uncertain_path(video_path), video_path.with_name(f"{video_path.stem}.es.srt")
        if uncertain.exists():
            found.append(SubtitleChoice("dudoso", f"{uncertain.name} (dudoso, al lado del video)"))
        if confirmed.exists():
            found.append(SubtitleChoice("es", f"{confirmed.name} (al lado del video)"))
        for sidecar in sidecar_subtitles(video_path):
            if sidecar.path in (uncertain, confirmed) or sidecar.language not in ("es", None):
                continue
            try:
                language = detect_language(_read_cues(sidecar.path))
            except OSError:
                continue
            if language == "es":
                found.append(SubtitleChoice(f"junto:{sidecar.path.name}", f"{sidecar.path.name} (al lado del video)"))
        candidates = [
            attempt
            for attempt in self.store.attempts(video_path)
            if attempt.verdict != "sin_srt_utilizable" and self._cached_download(attempt.source, attempt.candidate_id)
        ]
        candidates.sort(key=lambda a: (a.verdict == SyncVerdict.WRONG, -(a.score or -1.0)))
        for attempt in candidates:
            label = f"{attempt.source} #{attempt.candidate_id} ({attempt.verdict.replace('_', ' ')}"
            label += f", {attempt.score:.2f})" if attempt.score is not None else ")"
            found.append(
                SubtitleChoice(
                    f"candidato:{attempt.source}:{attempt.candidate_id}", label, attempt.verdict, attempt.score
                )
            )
        return found

    def choice_cues(self, video_path: Path, key: str) -> list[Cue]:
        """Las lineas de una de las opciones de `choices`.

        Args:
            video_path: Video.
            key: Clave de la opcion.

        Returns:
            Las lineas (vacio si no se pudo leer).

        Raises:
            ReviewError: Si el video no esta en la base o la opcion no es de ese video.
        """
        if key not in {choice.key for choice in self.choices(video_path)}:
            raise ReviewError("ese subtítulo no es de este video")
        if key == "dudoso":
            return _read_cues(_uncertain_path(video_path))
        if key == "es":
            return _read_cues(video_path.with_name(f"{video_path.stem}.es.srt"))
        if key.startswith("junto:"):
            return _read_cues(video_path.with_name(key.removeprefix("junto:")))
        _, source, candidate_id = key.split(":", 2)
        return self._candidate_cues(video_path, source, candidate_id)

    def use(self, video_path: Path, key: str) -> str:
        """Acepta una de las opciones como el subtitulo del video y lo da por resuelto.

        - Lo que ya esta al lado del video (`es` o `junto:...`): se acepta tal cual, sin
          tocar el archivo; el dudoso, si quedaba, va al respaldo.
        - El dudoso: pasa a ser `<video>.es.srt` (ver `accept`).
        - Un candidato de la cache: se escribe como `<video>.es.srt`, y lo que hubiera en
          español al lado (`.es.srt`, el dudoso, otros .srt en español) va al respaldo, para
          que el video no quede con dos subtitulos en español.

        Args:
            video_path: Video.
            key: Clave de la opcion (ver `choices`).

        Returns:
            Que se hizo, en una linea.

        Raises:
            ReviewError: Si la opcion no es de este video, esta vacia o hay una pasada en curso.
        """
        options = {choice.key: choice for choice in self.choices(video_path)}
        if key not in options:
            raise ReviewError("ese subtítulo no es de este video")
        label = options[key].label
        if key == "dudoso":
            return self.accept(video_path)
        if key == "es" or key.startswith("junto:"):
            path = video_path.with_name(f"{video_path.stem}.es.srt" if key == "es" else key.removeprefix("junto:"))
            with self._lock():
                record = self._record(video_path)
                leftover = _uncertain_path(video_path)
                if leftover.exists():
                    # si no, el dudoso queda al lado y el video tiene dos subtitulos en español
                    reason = f"sobrante al aceptar {path.name}"
                    _move_to_backup(self.store, self._stamp_dir(), video_path, leftover, reason)
                self.store.log_action(video_path, "aceptado", path, detail="a mano")
                accepted = replace(
                    record,
                    status=SubtitleStatus.IN_SYNC,
                    detail=f"aceptado a mano: {path.name}",
                    subtitle_path=str(path),
                    retry_after=None,
                    sidecars=_sidecar_signature(video_path),
                )
                self.store.put_video(accepted)
                renamed = tag_spanish(self.store, accepted)
            return f"{(renamed or path).name} aceptado"
        cues = drop_credits(self.choice_cues(video_path, key))
        if not cues:
            raise ReviewError("ese subtítulo está vacío")
        with self._lock():
            record = self._record(video_path)
            stamp = self._stamp_dir()
            confirmed = video_path.with_name(f"{video_path.stem}.es.srt")
            spanish = [video_path.with_name(k.removeprefix("junto:")) for k in options if k.startswith("junto:")]
            for old in (confirmed, _uncertain_path(video_path), *spanish):
                if old.exists():
                    _move_to_backup(self.store, stamp, video_path, old, f"reemplazado al elegir {label}")
            _write_srt(confirmed, cues)
            self.store.log_action(video_path, "elegido", confirmed, detail=f"a mano: {label}")
            self.store.put_video(
                replace(
                    record,
                    status=SubtitleStatus.IN_SYNC,
                    detail=f"elegido a mano: {label}",
                    subtitle_path=str(confirmed),
                    retry_after=None,
                    sidecars=_sidecar_signature(video_path),
                )
            )
        return f"{confirmed.name} listo (desde {label})"

    def _cached_download(self, source: str, candidate_id: str) -> Path | None:
        if self.cache_dir is None:
            return None
        base = candidate_id.split("@", 1)[0]
        path = self.cache_dir / "descargas" / f"{source}-{base}.bin"
        return path if path.exists() and path.with_suffix(".name").exists() else None

    def _candidate_cues(self, video_path: Path, source: str, candidate_id: str) -> list[Cue]:
        """Las lineas de un candidato guardado en la cache, eligiendo el archivo del episodio."""
        data = self._cached_download(source, candidate_id)
        if data is None:
            return []
        season, episode = _episode_of(video_path)
        _, _, numbered_as = candidate_id.partition("@")
        if numbered_as:
            # probado como un episodio vecino ("@S02E03"): se busca ese archivo dentro del pack
            season, episode = _episode_of(Path(numbered_as))
        with tempfile.TemporaryDirectory(prefix="misflix-subs-") as tmp:
            root = Path(tmp) / "x"
            try:
                files = extract_subtitle_archive(data.with_suffix(".name").read_text(), data.read_bytes(), root)
            except ExtractionError:
                return []
            names = [str(path.relative_to(root)) for path in files]
            chosen = pick_subtitle_files(names, season, episode, None) or names
            for name in chosen:
                cues = _read_cues(root / name)
                if detect_language(cues) in ("es", None) and cues:
                    return cues
        return []

    def preview(self, video_path: Path, samples: int = 8, key: str | None = None) -> SubtitlePreview:
        """Una muestra de un subtitulo y lo que dice la verificacion contra la referencia guardada.

        No extrae nada del video: usa la referencia que ya dejo en la cache una pasada.

        Args:
            video_path: Video.
            samples: Cuantas lineas mostrar.
            key: Que subtitulo mostrar (ver `choices`); por defecto, el primero.

        Returns:
            La vista previa.

        Raises:
            ReviewError: Si el video no esta en la base o la opcion no es de ese video.
        """
        options = self.choices(video_path)
        if key is None:
            if not options:
                return _empty_preview(
                    "No hay ningún subtítulo en español para este video, ni al lado ni entre los probados."
                )
            key = options[0].key
        label = next((choice.label for choice in options if choice.key == key), key)
        all_cues = self.choice_cues(video_path, key)
        file = _choice_file(video_path, key)
        if not all_cues:
            return replace(
                _empty_preview(f"{label} está vacío (no tiene ninguna línea): elige otro o recházalo."),
                file=file,
                key=key,
                label=label,
            )
        cues = dialogue_cues(all_cues) or all_cues
        reference = self._cached_reference(video_path)
        report = reference.check(cues) if reference and reference.available else None
        offsets = sorted(report.alignment.offsets) if report and report.alignment.offsets else []
        offset = offsets[len(offsets) // 2] if offsets else None
        lines = [_preview_line(cue, reference) for cue in _spread(cues, samples)]
        return SubtitlePreview(
            file=file,
            lines=lines,
            verdict=str(report.verdict) if report else None,
            reference=str(report.reference) if report else None,
            score=report.score if report else None,
            offset=offset,
            ratio=report.alignment.ratio if report else None,
            cuts=report.alignment.cuts if report else 0,
            advice=_advice(report, offset),
            can_adjust=report is not None and report.verdict == SyncVerdict.FIXABLE and key in ("dudoso", "es"),
            key=key,
            label=label,
        )

    def adjust(self, video_path: Path) -> str:
        """Aplica el ajuste de tiempos que encontro la verificacion y deja el resultado como `.es.srt`.

        El subtitulo original (y el `.es.srt` que hubiera) van al respaldo.

        Args:
            video_path: Video.

        Returns:
            Que se hizo, en una linea.

        Raises:
            ReviewError: Si no hay un ajuste seguro, no hay subtitulo o hay una pasada en curso.
        """
        with self._lock():
            record = self._record(video_path)
            file = self._subtitle_file(video_path)
            if file is None:
                raise ReviewError("no hay subtítulo para ajustar")
            reference = self._cached_reference(video_path)
            cues = _read_cues(file)
            report = reference.check(cues) if reference and reference.available else None
            if report is None or report.verdict != SyncVerdict.FIXABLE:
                raise ReviewError("no hay un ajuste seguro: la verificación no encontró cómo alinearlo")
            fixed = apply_alignment(cues, report)
            stamp = self._stamp_dir()
            confirmed = video_path.with_name(f"{video_path.stem}.es.srt")
            original = _move_to_backup(
                self.store, stamp, video_path, file, "ajustado a mano: queda la versión corregida"
            )
            if confirmed.exists():
                _move_to_backup(self.store, stamp, video_path, confirmed, "reemplazado al ajustar")
            _write_srt(confirmed, fixed)
            self.store.log_action(video_path, "ajustado", confirmed, original, f"a mano ({_describe(report)})")
            self.store.put_video(
                replace(
                    record,
                    status=SubtitleStatus.FIXED,
                    detail=f"ajustado a mano ({_describe(report)})",
                    subtitle_path=str(confirmed),
                    reference=str(report.reference),
                    score=report.score,
                    retry_after=None,
                    sidecars=_sidecar_signature(video_path),
                )
            )
        return f"{confirmed.name} ajustado y aceptado"

    def _subtitle_file(self, video_path: Path) -> Path | None:
        uncertain, confirmed = _uncertain_path(video_path), video_path.with_name(f"{video_path.stem}.es.srt")
        return uncertain if uncertain.exists() else (confirmed if confirmed.exists() else None)

    def _cached_reference(self, video_path: Path) -> _Reference | None:
        """La referencia que ya extrajo una pasada, si sigue valiendo para este archivo."""
        if self.cache_dir is None:
            return None
        folder = _reference_folder(self.cache_dir, video_path)
        try:
            stat = video_path.stat()
            meta = json.loads((folder / "meta.json").read_text())
        except OSError, ValueError:
            return None
        if meta != {"version": _REFERENCE_CACHE_VERSION, "size": stat.st_size, "mtime": stat.st_mtime}:
            return None
        info = self.store.get_probe(video_path, stat.st_size, stat.st_mtime)
        return _load_reference(folder, info.duration if info else 0.0)

    def review(self, video_path: Path) -> VideoReview:
        """El detalle de un video.

        Args:
            video_path: Video.

        Returns:
            Estado, intentos, cambios y archivos presentes.

        Raises:
            ReviewError: Si el video nunca se evaluo.
        """
        record = self._record(video_path)
        uncertain, confirmed = _uncertain_path(video_path), video_path.with_name(f"{video_path.stem}.es.srt")
        restorable = [
            action
            for action in self.store.backups(video_path)
            if action.file and action.backup and not Path(action.file).exists() and Path(action.backup).exists()
        ]
        return VideoReview(
            record=record,
            attempts=self.store.attempts(video_path),
            actions=self.store.actions(video_path),
            uncertain_file=uncertain if uncertain.exists() else None,
            subtitle_file=confirmed if confirmed.exists() else None,
            restorable=restorable,
        )

    def accept(self, video_path: Path) -> str:
        """Acepta el subtitulo dudoso: pasa a ser `<video>.es.srt` y el video queda resuelto.

        Si ya habia un `<video>.es.srt`, va al respaldo antes.

        Args:
            video_path: Video.

        Returns:
            Que se hizo, en una linea.

        Raises:
            ReviewError: Si no hay dudoso o hay una pasada en curso.
        """
        with self._lock():
            record = self._record(video_path)
            uncertain = _uncertain_path(video_path)
            if not uncertain.exists():
                raise ReviewError("no hay subtítulo dudoso para aceptar")
            confirmed = video_path.with_name(f"{video_path.stem}.es.srt")
            if confirmed.exists():
                reason = "reemplazado al aceptar el dudoso"
                _move_to_backup(self.store, self._stamp_dir(), video_path, confirmed, reason)
            uncertain.rename(confirmed)
            self.store.log_action(video_path, "aceptado", confirmed, detail=f"a mano (era {uncertain.name})")
            self.store.put_video(
                replace(
                    record,
                    status=SubtitleStatus.IN_SYNC,
                    detail="dudoso aceptado a mano",
                    subtitle_path=str(confirmed),
                    retry_after=None,
                    sidecars=_sidecar_signature(video_path),
                )
            )
        return f"{confirmed.name} aceptado"

    def reject(self, video_path: Path) -> str:
        """Rechaza el subtitulo dudoso: va al respaldo y el video se vuelve a buscar mas adelante.

        El candidato ya figura como probado, asi que la proxima busqueda no lo repite.

        Args:
            video_path: Video.

        Returns:
            Que se hizo, en una linea.

        Raises:
            ReviewError: Si no hay dudoso o hay una pasada en curso.
        """
        with self._lock():
            record = self._record(video_path)
            uncertain = _uncertain_path(video_path)
            if not uncertain.exists():
                raise ReviewError("no hay subtítulo dudoso para rechazar")
            _move_to_backup(self.store, self._stamp_dir(), video_path, uncertain, "rechazado a mano")
            retry = datetime.now(UTC) + _RETRY_NOT_FOUND
            self.store.put_video(
                replace(
                    record,
                    status=SubtitleStatus.NOT_FOUND,
                    detail=f"dudoso rechazado a mano; se vuelve a buscar desde el {retry:%d/%m}",
                    subtitle_path=None,
                    retry_after=retry.isoformat(timespec="seconds"),
                    sidecars=_sidecar_signature(video_path),
                )
            )
        return f"{uncertain.name} rechazado (quedó en el respaldo)"

    def retry(self, video_path: Path) -> str:
        """Pide volver a buscar el video en la proxima pasada, sin esperar el plazo de reintento.

        Args:
            video_path: Video.

        Returns:
            Que se hizo, en una linea.

        Raises:
            ReviewError: Si el video ya esta resuelto o hay una pasada en curso.
        """
        with self._lock():
            record = self._record(video_path)
            if record.status in {status.value for status in _DONE}:
                raise ReviewError("ese video ya tiene subtítulos: no hay nada que reintentar")
            self.store.put_video(replace(record, retry_after=None))
            self.store.log_action(video_path, "reintento", detail="pedido a mano")
        return "se vuelve a buscar en la próxima pasada"

    def restore(self, video_path: Path, backup: str) -> str:
        """Devuelve a su lugar un .srt del respaldo (la copia del respaldo se conserva).

        El video se reevalua solo en la proxima pasada, porque cambiaron sus .srt.

        Args:
            video_path: Video.
            backup: Ruta del respaldo, tal como figura en sus cambios.

        Returns:
            Que se hizo, en una linea.

        Raises:
            ReviewError: Si ese respaldo no es de este video, el original ya existe o
                hay una pasada en curso.
        """
        with self._lock():
            self._record(video_path)
            action = next((a for a in self.store.backups(video_path) if a.backup == backup and a.file), None)
            if action is None or action.file is None:
                raise ReviewError("ese respaldo no es de este video")
            original, copy = Path(action.file), Path(backup)
            if original.exists():
                raise ReviewError(f"ya existe {original.name}: no se pisa")
            if not copy.exists():
                raise ReviewError("la copia del respaldo ya no está")
            shutil.copy2(copy, original)
            self.store.log_action(video_path, "restaurado", original, copy, "a mano")
        return f"{original.name} restaurado; se revisa en la próxima pasada"

    def forget_missing(self, movies_dir: Path, series_dir: Path) -> int:
        """Olvida ya los videos que se borraron de la biblioteca (sin esperar la proxima pasada).

        Args:
            movies_dir: Carpeta de peliculas.
            series_dir: Carpeta de series.

        Returns:
            Cuantos se olvidaron.

        Raises:
            ReviewError: Si hay una pasada en curso.
        """
        with self._lock():
            return forget_missing(self.store, [movies_dir, series_dir], backup_dir=self.backup_dir)

    def _record(self, video_path: Path) -> VideoRecord:
        record = self.store.get_video(video_path)
        if record is None:
            raise ReviewError("ese video no está en la base de subtítulos")
        return record

    def _stamp_dir(self) -> Path:
        return self.backup_dir / f"{datetime.now(UTC):%Y-%m-%d_%H%M%S}_revision"

    @contextmanager
    def _lock(self) -> Iterator[None]:
        with exclusive_lock(self.lock_path) as acquired:
            if not acquired:
                raise ReviewError("hay una pasada de subtítulos en curso; prueba en un rato")
            yield


def open_review(state_dir: Path, database: Database | None = None, cache_dir: Path | None = None) -> SubtitleReview:
    """Arma la revision a mano con la base, el respaldo y el candado de siempre.

    Args:
        state_dir: Carpeta de estado (`~/.local/state/misflix`).
        database: Base a usar (ver `open_database`).
        cache_dir: Cache de misflix (`~/.cache/misflix`), para la vista previa.

    Returns:
        La revision.
    """
    return SubtitleReview(
        open_store(state_dir, database),
        state_dir / "subs-respaldo",
        state_dir / "subs.lock",
        cache_dir / "subs" if cache_dir else None,
    )


def _uncertain_cues(cues: Sequence[Cue], report: SyncReport) -> list[Cue]:
    """Lo que se escribe como dudoso: alineado si la alineacion tiene sentido, si no tal cual.

    Verificado en vivo: con puntaje 0 la alineacion puede mandar todo antes del segundo 0
    y `apply_alignment` lo descarta, asi quedaron dos `.es.dudoso.srt` de 1 byte. Si la
    alineacion pierde mas de la mitad de las lineas, se conservan los tiempos originales.
    """
    original = drop_credits(cues)
    aligned = apply_alignment(cues, report)
    return aligned if len(aligned) * 2 >= len(original) else original


def _empty_preview(advice: str) -> SubtitlePreview:
    return SubtitlePreview(None, [], None, None, None, None, None, 0, advice, False)


def _choice_file(video_path: Path, key: str) -> Path | None:
    """El archivo al lado del video de una opcion (None para un candidato de la cache)."""
    if key == "dudoso":
        return _uncertain_path(video_path)
    if key == "es":
        return video_path.with_name(f"{video_path.stem}.es.srt")
    if key.startswith("junto:"):
        return video_path.with_name(key.removeprefix("junto:"))
    return None


def _episode_of(video_path: Path) -> tuple[int | None, int | None]:
    """Temporada y episodio del nombre de un video (`...S02E02...`), o (None, None) si es una pelicula."""
    match = re.search(r"[Ss](\d{1,2})[Ee](\d{1,3})", video_path.name)
    return (int(match.group(1)), int(match.group(2))) if match else (None, None)


def _spread(cues: Sequence[Cue], count: int) -> list[Cue]:
    """`count` cues repartidos a lo largo del subtitulo (sin el primer y el ultimo 5%, suelen ser creditos)."""
    if len(cues) <= count:
        return list(cues)
    start, end = len(cues) // 20, len(cues) - len(cues) // 20 - 1
    step = (end - start) / max(1, count - 1)
    return [cues[round(start + i * step)] for i in range(count)]


def _preview_line(cue: Cue, reference: _Reference | None) -> PreviewLine:
    near = None
    if reference and reference.subtitles:
        best = min(reference.subtitles, key=lambda other: abs(other.start - cue.start))
        if abs(best.start - cue.start) <= 4.0:
            near = best.text
    speech = None
    if reference and reference.speech is not None:
        speech = any(start < cue.end and end > cue.start for start, end in reference.speech)
    return PreviewLine(cue.start, cue.text, near, speech)


def _advice(report: SyncReport | None, offset: float | None) -> str:
    if report is None:
        return "No hay referencia guardada para comparar: mira las líneas y decide a ojo."
    if report.verdict == SyncVerdict.IN_SYNC:
        return "Coincide con el video: puedes aceptarlo tal cual."
    if report.verdict == SyncVerdict.FIXABLE:
        shift = f"va desfasado {offset:+.1f} s" if offset else "los tiempos no calzan del todo"
        return f"Es de este video pero {shift}: conviene ajustarlo antes de aceptarlo."
    if report.verdict == SyncVerdict.WRONG:
        return "No parece de este video: lo mejor es rechazarlo."
    return "La verificación no es concluyente: compara las líneas con la referencia y decide."


def forget_missing(
    store: SubtitleStore, roots: Sequence[Path], present: set[Path] | None = None, backup_dir: Path | None = None
) -> int:
    """Olvida los videos de la base que ya no existen en la biblioteca.

    Si quedaron sus subtitulos en español al lado (`.es.srt`, `.es.dudoso.srt`, por
    ejemplo si se borro solo el video), van al respaldo: no sirven sin el video, pero
    no se borran por si acaso.

    Solo mira lo que esta bajo `roots`, y solo si la carpeta existe y tiene algo: con el
    disco sin montar no se olvida nada (si no, una pasada con el disco desconectado
    vaciaria la base).

    Args:
        store: Estado persistente.
        roots: Carpetas de peliculas y de series.
        present: Videos que se acaban de encontrar al recorrer la biblioteca (ahorra un
            `stat` por video); sin ellos, se comprueba cada archivo.
        backup_dir: Respaldo a donde mover los subtitulos sueltos (sin el, se dejan).

    Returns:
        Cuantos videos se olvidaron.
    """
    mounted = []
    for root in roots:
        try:
            if root.is_dir() and any(root.iterdir()):
                mounted.append(root)
        except OSError:
            continue
    forgotten = 0
    for record in store.videos():
        path = Path(record.path)
        if not any(path.is_relative_to(root) for root in mounted):
            continue
        if (path in present) if present is not None else path.exists():
            continue
        if present is not None and path.exists():
            continue
        if backup_dir is not None:
            stamp = backup_dir / f"{datetime.now(UTC):%Y-%m-%d_%H%M%S}_video-borrado"
            for suffix in (".es.srt", f"{_UNCERTAIN_SUFFIX}.srt"):
                leftover = path.with_name(f"{path.stem}{suffix}")
                if leftover.exists():
                    _move_to_backup(store, stamp, path, leftover, "el video ya no está")
        store.forget(path)
        forgotten += 1
    return forgotten


def tag_spanish(store: SubtitleStore, record: VideoRecord) -> Path | None:
    """Renombra a `<video>.es.srt` el subtitulo en uso de un video resuelto si no dice el idioma.

    Un `<video>.srt` sin idioma en el nombre los reproductores (Jellyfin) lo muestran como
    "desconocido". Solo se renombra si el video esta resuelto, el contenido es español y no
    existe ya un `<video>.es.srt` (nunca se pisa). Queda registrado en los cambios.

    Args:
        store: Estado persistente.
        record: Estado del video.

    Returns:
        El archivo renombrado, o None si no habia nada que hacer.
    """
    if record.status not in {SubtitleStatus.IN_SYNC, SubtitleStatus.FIXED, SubtitleStatus.DOWNLOADED}:
        return None
    video = Path(record.path)
    current = Path(record.subtitle_path or "")
    if current.name != f"{video.stem}.srt" or current.parent != video.parent:
        return None
    target = video.with_name(f"{video.stem}.es.srt")
    if target.exists() or not current.exists():
        return None
    try:
        if detect_language(_read_cues(current)) != "es":
            return None
    except OSError:
        return None
    current.rename(target)
    store.log_action(
        video, "etiquetado", target, detail=f"era {current.name}: se agrega .es para que se vea en español"
    )
    store.put_video(replace(record, subtitle_path=str(target), sidecars=_sidecar_signature(video)))
    return target


def _reference_folder(cache_dir: Path, video_path: Path) -> Path:
    """Carpeta de la cache donde queda la referencia extraida de un video."""
    return cache_dir / "referencias" / hashlib.sha1(str(video_path).encode()).hexdigest()[:20]


def _load_reference(folder: Path, duration: float) -> _Reference:
    """La referencia ya extraida en `folder` (subtitulo de referencia y niveles de voz)."""
    subtitles: tuple[Cue, ...] | None = None
    reference_path = folder / "referencia.srt"
    if reference_path.exists():
        dialogue = dialogue_cues(parse_srt(reference_path.read_text(encoding="utf-8", errors="replace")))
        minutes = max(duration, dialogue[-1].end if dialogue else 0.0) / 60
        if dialogue and len(dialogue) >= _MIN_REFERENCE_LINES_PER_MINUTE * minutes:
            subtitles = tuple(dialogue)
    levels_path = folder / "niveles.bin"
    levels = levels_from_bytes(levels_path.read_bytes()) if levels_path.exists() else []
    speech = tuple(detect_speech(levels)) if levels else None
    return _Reference(
        subtitles=subtitles,
        speech=speech or None,
        duration=duration or len(levels) * LEVEL_STEP_SECONDS,
    )


def _move_to_backup(store: SubtitleStore, stamp_dir: Path, video_path: Path, file: Path, reason: str) -> Path:
    """Mueve `file` al respaldo (con su ruta completa debajo) y lo registra."""
    destination = stamp_dir / file.relative_to(file.anchor)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(file, destination)
    store.log_action(video_path, "respaldado", file, destination, reason)
    return destination


def _uncertain_path(video_path: Path) -> Path:
    return video_path.with_name(f"{video_path.stem}{_UNCERTAIN_SUFFIX}.srt")


def _episodes_to_try(video: LibraryVideo) -> list[int | None]:
    """El episodio del video y despues sus vecinos (ver `_download_best`); `[None]` para una pelicula."""
    if video.kind != "episode" or video.season is None or video.episode is None:
        return [None]
    return [video.episode, *(n for n in (video.episode - 1, video.episode + 1) if n >= 1)]


def _episode_code(season: int, episode: int) -> str:
    return f"S{season:02d}E{episode:02d}"


def _queries(video: LibraryVideo, episode: int | None) -> list[str]:
    titles = [title for title in video.titles if normalize(title)][:2]
    if video.kind == "episode" and video.season is not None and episode is not None:
        code = _episode_code(video.season, episode)
        # el primer episodio de la temporada trae tambien los packs ("S01E01-11")
        pack = _episode_code(video.season, 1)
        return list(dict.fromkeys([f"{t} {code}" for t in titles] + [f"{t} {pack}" for t in titles]))
    return list(dict.fromkeys(f"{t} {video.year}" if video.year else t for t in titles))


def _tools_of(record: VideoRecord) -> frozenset[str]:
    return frozenset(filter(None, record.detected.split(",")))


def _read_cues(path: Path) -> list[Cue]:
    return parse_srt(decode_subtitle(path.read_bytes()))


def _write_srt(path: Path, cues: Sequence[Cue]) -> None:
    path.write_text(format_srt(cues), encoding="utf-8")


def _sidecar_signature(video_path: Path) -> str:
    parts = []
    for sidecar in sidecar_subtitles(video_path):
        try:
            parts.append(f"{sidecar.path.name}:{sidecar.path.stat().st_size}")
        except OSError:
            continue
    return "|".join(parts)


def _mtime(video: LibraryVideo) -> float:
    try:
        return video.path.stat().st_mtime
    except OSError:
        return 0.0


def _verified(report: SyncReport) -> bool:
    return report.verdict in (SyncVerdict.IN_SYNC, SyncVerdict.FIXABLE)


def _conclusively_wrong(report: SyncReport) -> bool:
    """Indica un "no coincide" contra el subtitulo de referencia: alcanza para sacar un .srt de la biblioteca.

    Contra la voz sola no alcanza (ver `_Reference.check`).
    """
    return report.verdict == SyncVerdict.WRONG and report.reference == ReferenceKind.SUBTITLES


def _rank(report: SyncReport) -> tuple[int, float]:
    order = {SyncVerdict.IN_SYNC: 3, SyncVerdict.FIXABLE: 2, SyncVerdict.UNCERTAIN: 1, SyncVerdict.WRONG: 0}
    return order[report.verdict], report.score


def _describe(report: SyncReport) -> str:
    return (
        f"{report.verdict} contra {report.reference}, puntaje {report.score:+.2f} "
        f"({report.significance:.1f} desvios sobre el azar), {report.alignment.cuts} cortes, "
        f"ratio {report.alignment.ratio:.4f}"
    )


def _with(
    base: VideoRecord,
    status: SubtitleStatus,
    detail: str,
    retry: timedelta | None = None,
    subtitle: Path | None = None,
    report: SyncReport | None = None,
) -> VideoRecord:
    retry_after = (datetime.now(UTC) + retry).isoformat(timespec="seconds") if retry else None
    return replace(
        base,
        status=status.value,
        detail=detail,
        subtitle_path=str(subtitle) if subtitle else None,
        reference=report.reference.value if report else None,
        score=round(report.score, 3) if report else None,
        retry_after=retry_after,
    )
