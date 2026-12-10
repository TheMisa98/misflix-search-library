"""Registro de cada descarga en la base, para el historial y el progreso en vivo.

La CLI y el centro de mando envuelven cada descarga en un `TrackedDownload`
(`DownloadTracker.begin`): se registra al empezar, va anotando la parte y los
bytes mientras baja (como mucho una vez por segundo, para no saturar la base) y
termina como `completa`, `fallida`, `interrumpida` o `cancelada`.

Una falla de la base (el contenedor apagado, por ejemplo) nunca corta una
descarga: se avisa una vez y esa descarga sigue sin registrarse.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import TracebackType

from misflix.core.models import Media
from misflix.core.ports import Database, ProgressCallback
from misflix.infra.download_store import (
    CANCELLED,
    COMPLETE,
    EXTRACTING,
    FAILED,
    INTERRUPTED,
    DownloadRecord,
    DownloadStore,
    now_iso,
)

ProgressFactory = Callable[[int, int], ProgressCallback]

__all__ = ["DownloadRecord", "DownloadStore", "DownloadTracker", "TrackedDownload"]

_PROGRESS_INTERVAL = 1.0


class DownloadTracker:
    """Fabrica de `TrackedDownload` contra una base (o ninguna, si no se pudo abrir).

    Attributes:
        store: Registro donde escribir, o None para no registrar nada.
        origin: Quien lanza las descargas (`cli` o `web`).
    """

    def __init__(
        self,
        store: DownloadStore | None,
        origin: str = "cli",
        warn: Callable[[str], None] = lambda _: None,
        clock: Callable[[], float] = time.monotonic,
    ):
        """Inicializa el rastreador.

        Args:
            store: Registro donde escribir, o None para no registrar nada.
            origin: Quien lanza las descargas (`cli` o `web`).
            warn: Donde avisar (una vez por descarga) si la base falla.
            clock: Reloj para espaciar las actualizaciones de progreso.
        """
        self.store = store
        self.origin = origin
        self._warn = warn
        self._clock = clock
        self._parent: Media | None = None

    def within(self, parent: Media) -> DownloadTracker:
        """Un rastreador igual que registra la ficha de `parent` (una serie) en cada descarga.

        Un episodio o un pack de temporada no tienen portada propia (o tienen una captura):
        el historial muestra la de la serie, con su año y sinopsis.

        Args:
            parent: Ficha de la serie.

        Returns:
            El rastreador nuevo (este no cambia).
        """
        tracker = DownloadTracker(self.store, self.origin, self._warn, self._clock)
        tracker._parent = parent
        return tracker

    @classmethod
    def open(
        cls, database: Database | None, origin: str = "cli", warn: Callable[[str], None] = lambda _: None
    ) -> DownloadTracker:
        """Rastreador sobre `database`; si la base no se puede abrir, uno que no registra.

        Args:
            database: Base a usar, o None para no registrar.
            origin: Quien lanza las descargas.
            warn: Donde avisar si la base falla.

        Returns:
            El rastreador.
        """
        if database is None:
            return cls(None, origin, warn)
        try:
            return cls(DownloadStore(database), origin, warn)
        except Exception as exc:  # una base caida no puede impedir descargar
            warn(f"No se pudo abrir el registro de descargas ({database.description}): {exc}")
            return cls(None, origin, warn)

    def begin(self, media: Media, option_label: str, urls: Sequence[str], destination: Path) -> TrackedDownload:
        """Registra el comienzo de una descarga.

        Args:
            media: Que se baja (titulo, tipo, repo).
            option_label: Opcion elegida (ej. "MEDIAFIRE (UHD 4K)").
            urls: Links a bajar, en orden de parte.
            destination: Carpeta destino.

        Returns:
            La descarga registrada, para ir anotando su progreso.
        """
        about = self._parent or media
        download_id: int | None = None
        if self.store is not None:
            try:
                download_id = self.store.start(
                    kind=media.kind.value,
                    title=media.title,
                    source=media.source,
                    option_label=option_label,
                    urls=urls,
                    destination=str(destination),
                    origin=self.origin,
                    pid=os.getpid(),
                    media_id=media.id,
                    cover_url=about.cover_url or media.cover_url,
                    year=about.year or media.year,
                    author=about.author or media.author,
                    synopsis=about.synopsis or media.synopsis,
                )
            except Exception as exc:
                self._warn(f"No se pudo registrar la descarga en la base: {exc}")
        return TrackedDownload(self.store if download_id is not None else None, download_id, self._warn, self._clock)


class TrackedDownload:
    """Una descarga registrada en curso. Tambien es un context manager.

    Al salir del `with` con una excepcion queda `interrumpida` (Ctrl+C) o
    `fallida`; si sale sin que nadie haya marcado como termino, `cancelada`.

    Attributes:
        id: Id en la base, o None si no se registra.
    """

    def __init__(
        self,
        store: DownloadStore | None,
        download_id: int | None,
        warn: Callable[[str], None],
        clock: Callable[[], float],
    ):
        """Inicializa la descarga registrada (ver `DownloadTracker.begin`).

        Args:
            store: Registro, o None si no se registra.
            download_id: Id en la base, o None si no se registra.
            warn: Donde avisar si la base falla.
            clock: Reloj para espaciar las actualizaciones de progreso.
        """
        self._store = store
        self.id = download_id
        self._warn = warn
        self._clock = clock
        self._finished = False
        self._last_progress = float("-inf")
        self.last_note = ""

    def __enter__(self) -> TrackedDownload:
        """Devuelve la propia descarga.

        Returns:
            La descarga.
        """
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Cierra el registro segun como termino el bloque.

        Args:
            exc_type: Tipo de la excepcion que salio del bloque, si hubo.
            exc: La excepcion, si hubo.
            traceback: Su traceback.
        """
        if self._finished:
            return
        if exc_type is not None and issubclass(exc_type, KeyboardInterrupt):
            self.interrupted()
        elif exc is not None:
            self.failed(str(exc) or type(exc).__name__)
        else:
            self.cancelled("terminó sin completarse")

    def wrap_factory(self, factory: ProgressFactory | None) -> ProgressFactory:
        """Envuelve una fabrica de progreso por parte para que tambien registre.

        Args:
            factory: Fabrica `(parte, partes) -> on_progress` de la barra de
                la terminal, o None.

        Returns:
            Una fabrica que hace lo mismo y ademas anota parte y bytes.
        """

        def wrapped(index: int, total: int) -> ProgressCallback:
            inner = factory(index, total) if factory else None
            self._update(force=True, part=index, parts=total, bytes_done=0, bytes_total=0)
            return self.wrap_callback(inner)

        return wrapped

    def wrap_callback(self, callback: ProgressCallback | None) -> ProgressCallback:
        """Envuelve un callback de progreso para que tambien registre los bytes.

        Args:
            callback: Callback `(bajados, total)` de la barra de la terminal, o None.

        Returns:
            Un callback que hace lo mismo y ademas anota los bytes (como mucho
            una vez por segundo, salvo al completar la parte).
        """

        def wrapped(done: int, total: int) -> None:
            if callback:
                callback(done, total)
            self._update(force=bool(total) and done >= total, bytes_done=done, bytes_total=total)

        return wrapped

    def note(self, detail: str) -> None:
        """Anota un problema sin terminar la descarga (ej. el error de un intento que se va a reintentar).

        Args:
            detail: Que paso, legible.
        """
        self.last_note = detail
        self._update(force=True, detail=detail)

    def gave_up(self) -> None:
        """Marca la descarga como fallida con el ultimo problema anotado (no se quiso reintentar mas)."""
        self.failed(self.last_note or "se dejó de reintentar")

    def extracting(self) -> None:
        """Marca que termino de bajar y esta descomprimiendo."""
        self._update(force=True, status=EXTRACTING, detail="")

    def complete(self, final_path: Path | None) -> None:
        """Marca la descarga como completa.

        Args:
            final_path: Archivo final ya organizado (video o libro), si se conoce.
        """
        self._finish(COMPLETE, "", final_path)

    def failed(self, detail: str) -> None:
        """Marca la descarga como fallida.

        Args:
            detail: Por que fallo, legible.
        """
        self._finish(FAILED, detail)

    def interrupted(self) -> None:
        """Marca la descarga como interrumpida (Ctrl+C, o el proceso se corto)."""
        self._finish(INTERRUPTED, "se cortó a mano; lo ya bajado queda en disco")

    def cancelled(self, detail: str = "") -> None:
        """Marca la descarga como cancelada (por ejemplo, no se quiso reintentar).

        Args:
            detail: Por que, legible.
        """
        self._finish(CANCELLED, detail)

    def _finish(self, status: str, detail: str, final_path: Path | None = None) -> None:
        self._finished = True
        changes: dict[str, str | int | None] = {"status": status, "detail": detail, "finished_at": now_iso()}
        if final_path is not None:
            changes["final_path"] = str(final_path)
        self._update(force=True, **changes)

    def _update(self, force: bool = False, **changes: str | int | None) -> None:
        if self._store is None or self.id is None:
            return
        now = self._clock()
        if not force and now - self._last_progress < _PROGRESS_INTERVAL:
            return
        self._last_progress = now
        try:
            self._store.update(self.id, **changes)
        except Exception as exc:  # la base no puede cortar una descarga en curso
            self._warn(f"Se dejó de registrar la descarga en la base: {exc}")
            self._store = None
