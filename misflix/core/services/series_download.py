"""Descarga de series sin terminal: packs de temporada y episodios sueltos o en lote.

El flujo (que antes vivia en `cli/download.py`, atado a los prompts) queda aca para que lo
usen igual la terminal y la interfaz web del centro de mando. Todo lo que el flujo
necesita de quien lo usa (elegir un servidor, mostrar progreso, conseguir los links que
deja el navegador, decidir si reintentar, avisar) pasa por `DownloadUI`: la CLI lo
implementa con Rich y prompts, la web con el estado de una descarga en curso.

Un episodio siempre termina en `<series_dir>/<Serie>/Season NN/<Serie> - SxxEyy.ext`, se
haya pedido suelto, en lote o dentro de un pack de temporada, y lo ya bajado se salta.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from misflix.core.models import DownloadOption, Media, MediaKind
from misflix.core.ports import ProgressCallback, SeriesProvider, SourceProvider
from misflix.core.services.download_service import (
    DownloadService,
    ExtractionError,
    group_episodes_by_season,
    is_mediafire_url,
    is_zpaste_url,
    parse_episode_code,
    sanitize_filename,
    season_folder_name,
)
from misflix.core.services.download_tracking import DownloadTracker, ProgressFactory

_URL_EPISODE_CODE_RE = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,2})")
_LABEL_RE = re.compile(r"^(?P<host>\S+)(?:\s*\((?P<quality>.+)\))?$")


class DownloadUI(Protocol):
    """Lo que el flujo de descarga necesita de quien lo usa (terminal o web)."""

    def info(self, text: str) -> None:
        """Un aviso neutro ("ya descargado, se salta")."""

    def warn(self, text: str) -> None:
        """Algo que salio mal pero no corta el lote ("se salta")."""

    def saved(self, path: Path) -> None:
        """Un archivo quedo listo en `path`."""

    def section(self, text: str) -> None:
        """Empieza un item de un lote ("Episodio 2/10: ...")."""

    def choose_option(self, options: list[DownloadOption]) -> DownloadOption | None:
        """Elige una opcion de descarga (None para saltar el item)."""

    def progress(self, description: str) -> AbstractContextManager[ProgressCallback]:
        """Progreso de un archivo, mientras dura el `with`."""

    def parts_progress(self) -> AbstractContextManager[ProgressFactory]:
        """Progreso de las partes de una descarga, mientras dura el `with`."""

    def browser_links(
        self, service: DownloadService, media: Media, option: DownloadOption, dest_dir: Path
    ) -> list[str]:
        """Los links que deja una opcion que se abre en el navegador (vacio si no se consiguieron)."""

    def retry[T](self, action: Callable[[], T], description: str, on_error: Callable[[str], None]) -> T | None:
        """Corre `action` reintentando los cortes de red; None si se da por vencida."""

    def episode(self, episode: Media) -> None:
        """Se va a bajar `episode` (la terminal muestra su portada)."""


@dataclass(frozen=True)
class SeriesPlan:
    """Lo que se puede bajar de una serie.

    Attributes:
        seasons_with_packs: Temporadas que tienen pack completo.
        episodes: Todos los episodios listados (fichas livianas).
    """

    seasons_with_packs: list[int]
    episodes: list[Media]

    @property
    def episodes_by_season(self) -> dict[int, list[Media]]:
        """Los episodios agrupados por temporada."""
        return group_episodes_by_season(self.episodes)


class SeriesDownloader:
    """Baja packs de temporada o episodios de una serie, uno atras del otro."""

    def __init__(
        self,
        provider: SourceProvider,
        series: Media,
        ui: DownloadUI,
        tracker: DownloadTracker,
        series_dir: Path,
        service: DownloadService | None = None,
    ):
        """Prepara la descarga.

        Args:
            provider: Provider que resolvio `series` (tiene que ser un `SeriesProvider`).
            series: Ficha de la serie.
            ui: Quien elige, muestra y avisa (terminal o web).
            tracker: Registro de descargas.
            series_dir: Carpeta de series de la biblioteca.
            service: Servicio de descargas (por defecto, uno nuevo).

        Raises:
            ValueError: Si `series` no es una serie o el provider no lista temporadas.
        """
        if series.kind != MediaKind.SERIES or not isinstance(provider, SeriesProvider):
            raise ValueError("este resultado no es una serie con temporadas")
        self.provider: SeriesProvider = provider
        self.series = series
        self.ui = ui
        self.tracker = tracker.within(series)
        self.series_dir = series_dir
        self.service = service or DownloadService()

    def plan(self) -> SeriesPlan:
        """Las temporadas con pack y los episodios de la serie.

        Returns:
            El plan.
        """
        return SeriesPlan(self.provider.get_seasons(self.series), self.provider.get_episodes(self.series))

    def season_packs(self, seasons: list[int], episodes: list[Media] | None = None) -> list[Path]:
        """Baja el pack completo de cada temporada de `seasons`.

        Una temporada ya completa se salta antes de abrir el navegador. La pagina del
        ad-locker lista un .rar independiente por episodio, asi que cada uno se baja y se
        extrae por separado (tratarlos como partes de un mismo unrar extraia solo el primero).

        Args:
            seasons: Temporadas, en orden.
            episodes: Episodios de la serie, si ya se pidieron (para saber si una
                temporada esta completa sin volver a pedirlos).

        Returns:
            Los videos que quedaron listos.
        """
        by_season = group_episodes_by_season(
            episodes if episodes is not None else self.provider.get_episodes(self.series)
        )
        series_dir = self.series_dir / sanitize_filename(self.series.title)
        preferred_host: str | None = None
        saved: list[Path] = []
        for index, season_number in enumerate(seasons, start=1):
            season_media = Media(
                id=f"{self.series.id}:season-{season_number}",
                title=f"{self.series.title} - Temporada {season_number}",
                kind=MediaKind.SERIES,
                source=self.series.source,
                page_url=self.series.page_url,
            )
            if len(seasons) > 1:
                self.ui.section(f"Temporada {index}/{len(seasons)}: {season_media.title}")
            folder_name = season_folder_name(season_number)
            season_dir = series_dir / folder_name

            expected = by_season.get(season_number, [])
            if expected and all(
                self.service.already_downloaded(
                    season_dir, self.service.resolve_episode_stem(self.series.title, e.title)
                )
                for e in expected
            ):
                self.ui.info(f"Temporada {season_number}: ya completa ({len(expected)} episodios), se salta.")
                continue

            options = self.provider.get_season_download_options(self.series, season_number)
            option = self._pick(options, preferred_host)
            if option is None:
                self.ui.warn(f"Temporada {season_number}: sin opciones de descarga, se salta.")
                continue
            preferred_host = option_host(option)

            if not option.opens_externally:
                if option.extension and (series_dir / f"{folder_name}{option.extension}").exists():
                    self.ui.info(f"Temporada {season_number}: ya descargada, se salta.")
                    continue
                path = self._download_file(season_media, option, series_dir, folder_name)
                if path:
                    saved.append(path)
                continue

            urls = self._links(season_media, option, series_dir)
            if not urls:
                self.ui.warn(f"Temporada {season_number}: no se consiguieron los links, se salta.")
                continue
            for url_index, url in enumerate(urls, start=1):
                code = parse_code_from_url(url)
                episode_number = code[1] if code else url_index
                stem = sanitize_filename(f"{self.series.title} - S{season_number:02d}E{episode_number:02d}")
                if self.service.already_downloaded(season_dir, stem):
                    self.ui.info(f"{stem}: ya descargado, se salta.")
                    continue
                self.ui.section(f"Episodio {url_index}/{len(urls)} de la temporada {season_number}")
                path = download_and_extract_episode(
                    self.service, season_media, [url], season_dir, stem, self.ui, self.tracker, option.label
                )
                if path:
                    saved.append(path)
        return saved

    def episodes(self, episodes: list[Media]) -> list[Path]:
        """Baja episodios sueltos (uno o un lote), en orden de temporada y episodio.

        Reusa en todos el servidor elegido en el primero, si esta disponible.

        Args:
            episodes: Episodios a bajar (fichas livianas de `plan().episodes`).

        Returns:
            Los videos que quedaron listos.
        """
        episodes = sorted(episodes, key=lambda e: parse_episode_code(e.title) or (0, 0))
        preferred_host: str | None = None
        saved: list[Path] = []
        for index, stub in enumerate(episodes, start=1):
            stem = self.service.resolve_episode_stem(self.series.title, stub.title)
            season_dir = self.service.resolve_season_dir(self.series.title, stub.title, self.series_dir)
            if self.service.already_downloaded(season_dir, stem):
                self.ui.info(f"{stem}: ya descargado, se salta.")
                continue

            episode = self.provider.get_media(stub.id)
            if len(episodes) > 1:
                self.ui.section(f"Episodio {index}/{len(episodes)}: {episode.title}")
            self.ui.episode(episode)

            option = self._pick(self.provider.get_download_options(episode), preferred_host)
            if option is None:
                self.ui.warn(f"{episode.title}: sin opciones de descarga, se salta.")
                continue
            preferred_host = option_host(option)

            stem = self.service.resolve_episode_stem(self.series.title, episode.title)
            season_dir = self.service.resolve_season_dir(self.series.title, episode.title, self.series_dir)
            if not option.opens_externally:
                path = self._download_file(replace(episode, title=stem), option, season_dir, stem)
            else:
                urls = self._links(episode, option, season_dir)
                if not urls:
                    self.ui.warn(f"{episode.title}: no se consiguieron los links, se salta.")
                    continue
                path = download_and_extract_episode(
                    self.service, episode, urls, season_dir, stem, self.ui, self.tracker, option.label
                )
            if path:
                saved.append(path)
        return saved

    def _pick(self, options: list[DownloadOption], preferred_host: str | None) -> DownloadOption | None:
        if not options:
            return None
        if preferred_host:
            same = next((o for o in options if option_host(o) == preferred_host), None)
            if same is not None:
                return same
        return self.ui.choose_option(options)

    def _links(self, media: Media, option: DownloadOption, dest_dir: Path) -> list[str]:
        urls = try_resolve_without_browser(self.provider, option)
        if urls is not None:
            self.ui.info("Link directo de Mediafire: no hace falta el navegador.")
            return urls
        return self.ui.browser_links(self.service, media, option, dest_dir)

    def _download_file(self, media: Media, option: DownloadOption, dest_dir: Path, stem: str) -> Path | None:
        """Un archivo que se baja directo (sin navegador ni extraccion)."""
        with self.tracker.begin(media, option.label, [option.url], dest_dir) as job:

            def attempt() -> Path | None:
                with self.ui.progress(stem) as on_progress:
                    return self.service.download(
                        media, option, dest_dir, filename_stem=stem, on_progress=job.wrap_callback(on_progress)
                    )

            path = self.ui.retry(attempt, description=stem, on_error=job.note)
            if path is None:
                job.gave_up()
                self.ui.warn(f"{stem}: se salta.")
                return None
            job.complete(path)
            self.ui.saved(path)
            return path


def download_and_extract_episode(
    service: DownloadService,
    media: Media,
    urls: list[str],
    dest_dir: Path,
    stem: str,
    ui: DownloadUI,
    tracker: DownloadTracker,
    option_label: str = "",
) -> Path | None:
    """Baja uno o mas links (partes) de un unico episodio y lo deja extraido en `dest_dir`.

    Args:
        service: Servicio de descargas.
        media: Media al que pertenecen los links.
        urls: Links (partes) del episodio.
        dest_dir: Carpeta de la temporada.
        stem: Nombre del archivo final, sin extension.
        ui: Quien muestra y avisa.
        tracker: Registro de descargas.
        option_label: Opcion elegida (para el registro).

    Returns:
        El video, o None si se salteo o no aparecio un video reconocible.
    """
    completed: dict[int, Path] = {}
    with tracker.begin(replace(media, title=stem), option_label, urls, dest_dir) as job:

        def attempt() -> list[Path]:
            with ui.parts_progress() as factory:
                return service.download_parts(
                    media,
                    urls,
                    dest_dir,
                    folder_name=stem,
                    progress_factory=job.wrap_factory(factory),
                    completed=completed,
                )

        if ui.retry(attempt, description=stem, on_error=job.note) is None:
            job.gave_up()
            ui.warn(f"{stem}: se salta.")
            return None
        job.extracting()
        final_path = extract_and_flatten(service, stem, dest_dir, ui)
        if final_path:
            job.complete(final_path)
            ui.saved(final_path)
        else:
            job.failed("no se pudo descomprimir o no apareció un video reconocible")
        return final_path


def extract_and_flatten(service: DownloadService, stem: str, dest_dir: Path, ui: DownloadUI) -> Path | None:
    """Extrae lo bajado en `dest_dir/<stem>` y deja el video directo en `dest_dir`.

    Args:
        service: Servicio de descargas.
        stem: Carpeta donde se bajo, y nombre del video final.
        dest_dir: Carpeta donde debe quedar el video.
        ui: Quien avisa si algo falla.

    Returns:
        El video, o None si fallo la extraccion o no aparecio un video reconocible.
    """
    try:
        video_path = service.extract_and_organize(stem, dest_dir)
    except ExtractionError as exc:
        ui.warn(f'No se pudo extraer {stem} ({exc}). A mano: cd "{dest_dir / stem}" && unrar x -pzonaleros *.rar')
        return None
    if not video_path:
        ui.warn(f"{stem}: no se encontró un video reconocible.")
        return None
    final_path = dest_dir / video_path.name
    if video_path != final_path:
        video_path.rename(final_path)
    try:
        video_path.parent.rmdir()
    except OSError:
        pass
    return final_path


def try_resolve_without_browser(provider: SourceProvider, option: DownloadOption) -> list[str] | None:
    """Prueba resolver `option.url` sin abrir el navegador.

    zona-leros ya decodifica su ad-locker al armar las opciones, asi que `option.url`
    suele ser el destino real: Mediafire es el link buscado; un paste de zpaste exige el
    Turnstile en el navegador si o si. Otra cosa se prueba con un GET directo, que a
    veces es una cadena de redirects hasta Mediafire (verificado en vivo).

    Args:
        provider: Provider que resolvio la opcion (con `http.try_get` para el GET de prueba).
        option: Opcion `opens_externally`.

    Returns:
        El link directo de Mediafire, o None si hace falta el navegador.
    """
    if is_mediafire_url(option.url):
        return [option.url]
    if is_zpaste_url(option.url):
        return None
    try_get = getattr(getattr(provider, "http", None), "try_get", None)
    if try_get is None:
        return None
    response = try_get(option.url)
    if response is None:
        return None
    final_url = str(response.url)
    return [final_url] if is_mediafire_url(final_url) else None


def parse_code_from_url(url: str) -> tuple[int, int] | None:
    """El codigo de temporada/episodio en la url de un archivo (".../RCKYMRTS01E01_ZL.rar/file").

    Args:
        url: Url del archivo.

    Returns:
        `(temporada, episodio)`, o None si no lo trae.
    """
    match = _URL_EPISODE_CODE_RE.search(url)
    return (int(match.group(1)), int(match.group(2))) if match else None


def option_host(option: DownloadOption) -> str:
    """El servidor de una opcion, sin la calidad ("MEGA (1080p)" -> "MEGA").

    Args:
        option: Opcion de descarga.

    Returns:
        El servidor en mayusculas.
    """
    match = _LABEL_RE.match(option.label)
    return (match.group("host") if match else option.label).upper()
