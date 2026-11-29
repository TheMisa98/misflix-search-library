import time
from collections.abc import Callable, Iterator
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import typer
from rich.markup import escape
from rich.progress import Progress

from misflix.config.settings import get_settings
from misflix.core.models import BOOK_KINDS, MOVIE_KINDS, DownloadOption, Media, MediaKind
from misflix.core.ports import ProgressCallback, SeriesProvider, SourceProvider
from misflix.core.services import series_download
from misflix.core.services.download_service import (
    LINK_ERRORS,
    DownloadService,
    DownloadTracker,
    ExtractionError,
    ProgressFactory,
    describe_link_error,
    group_episodes_by_season,
    is_zpaste_url,
    open_database,
)
from misflix.core.services.series_download import SeriesDownloader
from misflix.providers.registry import get_provider
from misflix.ui import prompts
from misflix.ui.image_render import FetchBytes
from misflix.ui.labels import kind_label

app = typer.Typer(help="Descargar un resultado ya encontrado, por su repo y su id.")


def run_with_retry[T](
    action: Callable[[], T],
    description: str,
    progress: Progress | None = None,
    on_error: Callable[[str], None] | None = None,
) -> T | None:
    """Ejecuta `action` y, si falla con un link caido, pregunta si reintentar.

    `action` es tipicamente una descarga que puede fallar con uno de
    `LINK_ERRORS` — en la practica, casi siempre un timeout de red a mitad
    de una descarga de varios GB, no necesariamente un link caido. Sin este
    reintento, despues de un timeout el flujo volvia directo al prompt de
    busqueda sin ofrecer nada mas — confuso, porque un numero ahi se
    interpreta como resultado de busqueda, no como "reintentar la opcion 4"
    (se vio pasar en vivo: eligio "4" pensando en la opcion de descarga y
    termino disparando una busqueda nueva por "4"). Reintentar reusa la
    misma opcion/urls ya resueltas, asi que no hace falta volver a abrir el
    navegador ni pegar los mismos links de nuevo.

    Args:
        action: Callable sin argumentos a ejecutar (y, si falla, reintentar).
        description: Texto para el mensaje de error si `action` falla.
        progress: Si `action` comparte una barra de progreso con otros items
            del mismo batch (ver `_download_season_packs_batch`), se pausa
            mientras se pregunta: el refresco en vivo de rich compite por la
            terminal con el prompt si se lo deja andando. Cuando `action`
            arma su propia barra, no hace falta pasarlo aca — el `with` ya
            se cierra solo al propagarse la excepcion, antes de llegar aca.
        on_error: Se llama con el motivo legible de cada falla (ej. para
            anotarla en el registro de descargas, ver `TrackedDownload.note`).

    Returns:
        El resultado de `action`, o None si el usuario decide no reintentar
        mas.
    """
    while True:
        try:
            return action()
        except LINK_ERRORS as exc:
            if progress is not None:
                progress.stop()
            reason = describe_link_error(exc)
            if on_error is not None:
                on_error(reason)
            prompts.console.print(
                f"[error]No se pudo descargar {escape(description)}: {escape(reason)}.[/error]\n"
                "[pista]Si reintentas, sigue desde donde quedó: lo que ya terminó no se vuelve a bajar.[/pista]"
            )
            retry = prompts.confirm("¿Reintentar la descarga?", default=True)
            if progress is not None:
                progress.start()
            if not retry:
                return None


@lru_cache(maxsize=1)
def download_tracker() -> DownloadTracker:
    """Rastreador de descargas de este proceso (ver `core/services/download_tracking.py`).

    Returns:
        El rastreador sobre la base configurada (PostgreSQL o el SQLite de
        siempre). Si la base no responde, uno que no registra nada.
    """
    settings = get_settings()
    database = open_database(settings.database_url, settings.state_dir)
    return DownloadTracker.open(database, origin="cli", warn=_warn_tracking)


def _warn_tracking(message: str) -> None:
    prompts.console.print(f"[pista]{escape(message)}[/pista]")


def progress_callback(progress: Progress, description: str, waiting: str | None = None) -> ProgressCallback:
    """Crea una tarea en `progress` y devuelve el callback que la actualiza.

    Centraliza el trio "crear tarea, definir on_progress, devolverlo" que se
    repetia identico en cada punto de descarga de este modulo.

    Args:
        progress: Barra de progreso donde crear la tarea.
        description: Texto a mostrar para la tarea.
        waiting: Si se da, se muestra junto a `description` hasta que llegan
            los primeros datos (ej. "conectando…" mientras se resuelve el
            link de Mediafire): antes la barra quedaba en "0/? bytes" sin
            decir que estaba pasando.

    Returns:
        Callback `(bytes_descargados, bytes_totales)` que actualiza esa
        tarea a medida que se llama.
    """
    initial = f"{description} [pista]· {waiting}[/pista]" if waiting else description
    task_id = progress.add_task(initial, total=None)
    started = waiting is None

    def on_progress(downloaded: int, total_bytes: int) -> None:
        nonlocal started
        if not started:
            progress.update(task_id, description=description)
            started = True
        progress.update(task_id, total=total_bytes or None, completed=downloaded)

    return on_progress


def part_progress_factory(progress: Progress) -> ProgressFactory:
    """Fabrica de progreso para `DownloadService.download_parts`.

    Crea una tarea "Parte N/total" por parte, todas en la misma `progress`.

    Args:
        progress: Barra de progreso donde crear cada tarea.

    Returns:
        Fabrica `(indice, total) -> on_progress` para pasarle a
        `download_parts`.
    """
    return lambda index, total: progress_callback(progress, f"Parte {index}/{total}", waiting="conectando…")


def _collect_links_via_browser(
    service: DownloadService, media: Media, option: DownloadOption, dest_dir: Path
) -> list[str]:
    """Abre `option` en el navegador y consigue los links que deja al resolverla.

    Si `option.url` es un paste de zpaste (el destino del ad-locker de
    zona-leros), los links se toman solos de la cache del navegador apenas el
    usuario completa la verificacion, sin copiarlos (ver
    `DownloadService.links_from_browser_cache`). Si no aparecen (otro sitio,
    el navegador no guardo la respuesta, o el usuario prefiere pegarlos), cae
    al paso manual de siempre.

    Args:
        service: Servicio de descargas.
        media: Media al que pertenece la opcion.
        option: Opcion `opens_externally` a resolver.
        dest_dir: Carpeta destino (`DownloadService.download` la pide, aunque
            para una opcion que se abre en el navegador no escribe nada).

    Returns:
        Los links, o vacio si el usuario cancelo el paso manual.
    """
    opened_at = time.time()
    service.download(media, option, dest_dir)

    if is_zpaste_url(option.url):
        urls = prompts.wait_for_browser_links(lambda: service.links_from_browser_cache(option.url, opened_at))
        if urls:
            return urls
    return prompts.collect_direct_links()


class TerminalUI:
    """`DownloadUI` de la terminal: los mismos prompts, mensajes y barras de siempre."""

    def __init__(self, fetch_bytes: FetchBytes | None = None):
        """Inicializa la interfaz.

        Args:
            fetch_bytes: Callback para bajar portadas (ver `run_download_flow`).
        """
        self.fetch_bytes = fetch_bytes

    def info(self, text: str) -> None:
        """Aviso neutro."""
        prompts.console.print(f"[pista]{escape(text)}[/pista]")

    def warn(self, text: str) -> None:
        """Algo que salio mal pero no corta el lote."""
        prompts.console.print(f"[aviso]{escape(text)}[/aviso]")

    def saved(self, path: Path) -> None:
        """Un archivo quedo listo."""
        prompts.console.print(f"[exito]✔ Listo:[/exito] {escape(str(path))}")

    def section(self, text: str) -> None:
        """Empieza un item de un lote."""
        prompts.console.rule(text)

    def choose_option(self, options: list[DownloadOption]) -> DownloadOption | None:
        """Pregunta que opcion bajar."""
        return prompts.choose_option(options)

    @contextmanager
    def progress(self, description: str) -> Iterator[ProgressCallback]:
        """Barra de progreso de un archivo."""
        with prompts.progress_bar() as bar:
            yield progress_callback(bar, description)

    @contextmanager
    def parts_progress(self) -> Iterator[ProgressFactory]:
        """Barra de progreso con una tarea por parte."""
        with prompts.progress_bar() as bar:
            yield part_progress_factory(bar)

    def browser_links(
        self, service: DownloadService, media: Media, option: DownloadOption, dest_dir: Path
    ) -> list[str]:
        """Abre el navegador y toma los links (o pide pegarlos)."""
        return _collect_links_via_browser(service, media, option, dest_dir)

    def retry[T](self, action: Callable[[], T], description: str, on_error: Callable[[str], None]) -> T | None:
        """Pregunta si reintentar cada corte de red."""
        return run_with_retry(action, description=description, on_error=on_error)

    def episode(self, episode: Media) -> None:
        """Muestra la portada del episodio."""
        prompts.show_cover(episode, fetch_bytes=self.fetch_bytes, landscape=True)


# Re-exportados con su nombre de siempre (los usan `cli/links.py` y los tests).
_try_resolve_without_browser = series_download.try_resolve_without_browser
_parse_code_from_url = series_download.parse_code_from_url


def extract_and_flatten(service: DownloadService, stem: str, dest_dir: Path) -> Path | None:
    """Extrae lo bajado en `dest_dir/<stem>` y deja el video en `dest_dir` (ver `series_download`).

    Args:
        service: Servicio de descargas.
        stem: Carpeta donde se bajo, y nombre del video final.
        dest_dir: Carpeta donde debe quedar el video.

    Returns:
        El video, o None si no se pudo.
    """
    return series_download.extract_and_flatten(service, stem, dest_dir, TerminalUI())


def download_and_extract_episode(
    service: DownloadService, media: Media, urls: list[str], dest_dir: Path, stem: str
) -> Path | None:
    """Baja y extrae un episodio, con la interfaz de la terminal (ver `series_download`).

    Args:
        service: Servicio de descargas.
        media: Media al que pertenecen los links.
        urls: Links (partes) del episodio.
        dest_dir: Carpeta de la temporada.
        stem: Nombre del archivo final.

    Returns:
        El video, o None si se salteo.
    """
    return series_download.download_and_extract_episode(
        service, media, urls, dest_dir, stem, TerminalUI(), download_tracker()
    )


def _series_downloader(provider: SourceProvider, series: Media, fetch_bytes: FetchBytes | None) -> SeriesDownloader:
    return SeriesDownloader(provider, series, TerminalUI(fetch_bytes), download_tracker(), get_settings().series_dir)


def _download_season_packs_batch(provider: SeriesProvider, series: Media, seasons: list[int]) -> None:
    """Baja uno o mas packs de temporada (confirma si son varios; Ctrl+C corta prolijo)."""
    if len(seasons) > 1 and not prompts.confirm_batch_download(len(seasons), unit="temporadas"):
        return
    try:
        _series_downloader(provider, series, None).season_packs(seasons)
    except KeyboardInterrupt:
        prompts.console.print(
            "\n[aviso]Descarga interrumpida. Lo que ya se bajó queda guardado: "
            "vuelve a elegir lo mismo para seguir donde quedaste.[/aviso]"
        )


def _download_episodes_batch(
    provider: SourceProvider, series: Media, episodes: list[Media], fetch_bytes: FetchBytes | None
) -> None:
    """Baja uno o mas episodios sueltos (confirma si son varios; Ctrl+C corta prolijo)."""
    if len(episodes) > 1 and not prompts.confirm_batch_download(len(episodes)):
        return
    try:
        _series_downloader(provider, series, fetch_bytes).episodes(episodes)
    except KeyboardInterrupt:
        prompts.console.print(
            "\n[aviso]Descarga interrumpida. Lo que ya se bajó queda guardado: "
            "vuelve a elegir lo mismo para seguir donde quedaste.[/aviso]"
        )


def run_download_flow(provider: SourceProvider, media: Media) -> None:
    """Flujo completo de descarga para un media ya resuelto.

    Muestra la portada, deja elegir una opcion, y la baja (streaming
    directo, o abrir en el navegador + pegar links + progreso). Una serie no
    tiene descargas propias (`get_download_options` viene vacio), asi que en
    ese caso `_download_series` se hace cargo de elegir que bajar (pack de
    temporada, episodio suelto, o en lote) y de todo el resto por su cuenta;
    lo que sigue en esta funcion es entonces solo el camino de
    pelicula/libro. Para un libro, elegir el formato (epub/pdf) ya es la
    unica decision que hay que tomar (no hay servidor/calidad para elegir,
    ni carpeta destino que configurar — siempre es `settings.books_dir`), asi
    que no se repite esa eleccion como una confirmacion aparte: se avisa
    donde va a quedar y se descarga directo (ver `prompts.choose_option`).

    Interrumpir con Ctrl+C corta prolijo (sin traceback) en vez de propagarse
    — lo que ya se haya bajado/extraido queda en disco tal cual (los batches
    de serie, ver `_download_episodes_batch`/`_download_season_packs_batch`,
    ademas saltan solos lo ya hecho en la proxima corrida).

    Args:
        provider: Provider que resolvio `media`.
        media: Media ya resuelto (via `get_media`), a descargar.
    """
    try:
        _run_download_flow(provider, media)
    except KeyboardInterrupt:
        prompts.console.print("\n[aviso]Descarga interrumpida. Lo que ya se bajó queda guardado.[/aviso]")


def _run_download_flow(provider: SourceProvider, media: Media) -> None:
    """Cuerpo de `run_download_flow`, separado para envolverlo en un try/except Ctrl+C."""
    http = getattr(provider, "http", None)
    fetch_bytes = (lambda url: http.get(url).content) if http else None
    prompts.show_cover(media, fetch_bytes=fetch_bytes)

    options = provider.get_download_options(media)
    if not options:
        _download_series(provider, media, fetch_bytes)
        return

    option = prompts.choose_option(options, kind=media.kind)
    if option is None:
        return

    settings = get_settings()
    if media.kind == MediaKind.MOVIE:
        dest_dir = settings.movies_dir
    elif media.kind == MediaKind.SERIES:
        dest_dir = settings.series_dir
    else:
        dest_dir = settings.books_dir

    service = DownloadService()

    if option.opens_externally:
        urls = _try_resolve_without_browser(provider, option)
        if urls is None:
            if not prompts.confirm_open_externally(media, option):
                return
            urls = _collect_links_via_browser(service, media, option, dest_dir)
            if not urls:
                return
        else:
            prompts.console.print("[pista]Link directo de Mediafire: no hace falta el navegador.[/pista]")

        with prompts.console.status("[info]Buscando el nombre de la carpeta…[/info]"):
            folder_name = service.resolve_folder_name(media)

        completed: dict[int, Path] = {}
        with download_tracker().begin(media, option.label, urls, dest_dir / folder_name) as job:

            def try_download_parts() -> list[Path]:
                with prompts.progress_bar() as progress:
                    return service.download_parts(
                        media,
                        urls,
                        dest_dir,
                        folder_name=folder_name,
                        progress_factory=job.wrap_factory(part_progress_factory(progress)),
                        completed=completed,
                    )

            saved_paths = run_with_retry(try_download_parts, description=media.title, on_error=job.note)
            if saved_paths is None:
                job.gave_up()
                return

            parts = f"{len(saved_paths)} partes" if len(saved_paths) > 1 else "1 archivo"
            prompts.console.print(
                f"[pista]Descarga completa ({parts}) en {escape(str(dest_dir / folder_name))}[/pista]"
            )

            job.extracting()
            with prompts.console.status("[info]Descomprimiendo…[/info]"):
                extraction_error: ExtractionError | None
                try:
                    video_path = service.extract_and_organize(folder_name, dest_dir)
                except ExtractionError as exc:
                    video_path = None
                    extraction_error = exc
                else:
                    extraction_error = None

            if extraction_error:
                job.failed(f"no se pudo descomprimir: {extraction_error}")
                prompts.console.print(
                    f"[error]No se pudo descomprimir solo ({escape(str(extraction_error))}).[/error]\n"
                    f'[pista]Puedes hacerlo a mano: cd "{escape(str(dest_dir / folder_name))}" && '
                    f"unrar x -pzonaleros *.rar[/pista]"
                )
            elif video_path:
                job.complete(video_path)
                prompts.console.print(f"[exito]✔ Listo:[/exito] {escape(str(video_path))}")
            else:
                job.failed("no apareció un video reconocible en lo descargado")
                prompts.console.print("[aviso]No apareció un video reconocible en lo descargado.[/aviso]")
            return

    if media.kind == MediaKind.BOOK:
        prompts.console.print(f"[pista]Descargando en {escape(str(dest_dir))}[/pista]")
    elif not prompts.confirm_download(media, option, dest_dir):
        return

    with download_tracker().begin(media, option.label, [option.url], dest_dir) as job:

        def try_download() -> Path | None:
            with prompts.progress_bar() as progress:
                on_progress = job.wrap_callback(progress_callback(progress, media.title))
                return service.download(media, option, dest_dir, on_progress=on_progress)

        dest_path = run_with_retry(try_download, description=media.title, on_error=job.note)
        if dest_path:
            job.complete(dest_path)
            prompts.console.print(f"[exito]✔ Guardado en[/exito] {escape(str(dest_path))}")
        else:
            job.gave_up()


def _download_series(provider: SourceProvider, series: Media, fetch_bytes: FetchBytes | None) -> None:
    """Elige que bajar de una serie y descarga.

    Una serie no tiene descargas propias, asi que primero hay que elegir que
    bajar — el pack de una temporada (o de todas las que tengan pack), un
    episodio suelto, o todos los episodios de una temporada / de la serie
    entera en lote (uno por uno, para series o sitios que no ofrecen ningun
    pack armado) — y despues bajarlo del todo aca mismo: a diferencia de una
    pelicula/libro, no hay una unica opcion que darle de vuelta a
    `run_download_flow`.

    Args:
        provider: Provider que resolvio `series`.
        series: Media de la ficha de la serie.
        fetch_bytes: Callback para bajar portadas (ver `run_download_flow`).
    """
    if series.kind != MediaKind.SERIES or not isinstance(provider, SeriesProvider):
        prompts.console.print("[aviso]Este resultado no tiene opciones de descarga.[/aviso]")
        return

    seasons_with_packs = provider.get_seasons(series)
    mode = prompts.choose_series_mode(seasons_with_packs)
    if mode is None:
        return

    if mode == "season_pack":
        season_number = prompts.choose_season(seasons_with_packs)
        if season_number is None:
            return
        _download_season_packs_batch(provider, series, [season_number])
        return

    if mode == "all_season_packs":
        _download_season_packs_batch(provider, series, seasons_with_packs)
        return

    episodes = provider.get_episodes(series)
    if not episodes:
        prompts.console.print("[aviso]No se encontraron episodios para esta serie.[/aviso]")
        return

    if mode == "episode":
        episode_stub = prompts.choose_episode(episodes)
        if episode_stub is None:
            return
        _download_episodes_batch(provider, series, [episode_stub], fetch_bytes)
        return

    if mode == "season_batch":
        groups = group_episodes_by_season(episodes)
        season_number = prompts.choose_season(sorted(groups))
        if season_number is None:
            return
        _download_episodes_batch(provider, series, groups[season_number], fetch_bytes)
        return

    _download_episodes_batch(provider, series, episodes, fetch_bytes)


@app.command(
    "movies",
    help="Descarga una película o serie ya identificada por su repo y su id (lo usa el flujo de búsqueda).",
)
def movies(
    source: str = typer.Argument(help="Repo del resultado (ej. zona-leros)."),
    media_id: str = typer.Argument(help="Id del resultado dentro de ese repo."),
) -> None:
    """Descarga una pelicula o serie ya identificada.

    Args:
        source: Nombre del repo (ver `misflix search movies`).
        media_id: Id del resultado dentro de ese repo.
    """
    _download(source, media_id, kinds=MOVIE_KINDS, expected="una película o serie")


@app.command("books", help="Descarga un libro ya identificado por su repo y su id (lo usa el flujo de búsqueda).")
def books(
    source: str = typer.Argument(help="Repo del resultado (ej. lectulandia)."),
    media_id: str = typer.Argument(help="Id del resultado dentro de ese repo."),
) -> None:
    """Descarga un libro ya identificado.

    Args:
        source: Nombre del repo (ver `misflix search books`).
        media_id: Id del resultado dentro de ese repo.
    """
    _download(source, media_id, kinds=BOOK_KINDS, expected="un libro")


def _download(source: str, media_id: str, kinds: AbstractSet[MediaKind], expected: str) -> None:
    """Resuelve `media_id` en `source` y arranca el flujo de descarga si el tipo coincide.

    Args:
        source: Nombre del repo.
        media_id: Id del resultado dentro de ese repo.
        kinds: `MediaKind`s validos para el comando que llamo (movies/books).
        expected: Que se esperaba, para el mensaje de error si el tipo no
            coincide (ej. "un libro").

    Raises:
        typer.Exit: Si `media.kind` no esta en `kinds`.
    """
    provider = get_provider(source)
    media = provider.get_media(media_id)
    if media.kind not in kinds:
        prompts.console.print(
            f"[error]«{escape(media_id)}» en {escape(source)} es {kind_label(media.kind).lower()}, "
            f"no {expected}.[/error]"
        )
        raise typer.Exit(code=1)
    run_download_flow(provider, media)
