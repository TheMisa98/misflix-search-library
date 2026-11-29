from pathlib import Path

import typer
from rich.markup import escape

from misflix.cli import download as cli_download
from misflix.cli.download import ExtractionError, download_and_extract_episode, part_progress_factory, run_with_retry
from misflix.config.settings import get_settings
from misflix.core.models import Media, MediaKind
from misflix.core.services.download_service import DownloadService, sanitize_filename, season_folder_name
from misflix.ui import prompts

app = typer.Typer(help="Descargar links que ya tienes (por ejemplo, de Mediafire) y dejarlos en la biblioteca.")

_MANUAL_SOURCE = "manual"

_INSERT_INTRO = (
    "Pega los links que ya tienes guardados.\n"
    "[pista]Puedes pegarlos todos juntos y en cualquier orden: se ordenan solos por el "
    "número de parte (partN) del archivo. Una línea vacía termina.[/pista]"
)

_MOVIE, _EPISODE, _SEASON_PACK, _BOOK = (
    "Una película",
    "Un episodio de una serie",
    "Una temporada completa (un link por episodio)",
    "Un libro",
)


def _make_media(title: str, kind: MediaKind) -> Media:
    """Arma un `Media` sintetico para un item insertado a mano (sin provider real).

    Args:
        title: Titulo tal como lo escribio el usuario.
        kind: Tipo de contenido.

    Returns:
        Un `Media` valido para pasarle a `DownloadService` (id/source/page_url
        no importan aca — nada los vuelve a resolver contra un provider).
    """
    return Media(id="manual", title=title, kind=kind, source=_MANUAL_SOURCE, page_url="")


def paste() -> None:
    """Pregunta que se va a pegar (pelicula, serie o libro) y arranca ese flujo.

    Es la entrada de `misflix pegar` y del menu interactivo: a diferencia de
    `links movies`/`links books`, no hace falta saber de antemano que
    subcomando corresponde.
    """
    _run_kind(prompts.choose_from_list("¿Qué vas a descargar?", [_MOVIE, _EPISODE, _SEASON_PACK, _BOOK]))


@app.command("movies", help="Descarga links que ya tienes de una película o de una serie.")
def movies() -> None:
    """Inserta links ya resueltos de una pelicula o serie."""
    _run_kind(prompts.choose_from_list("¿Qué vas a descargar?", [_MOVIE, _EPISODE, _SEASON_PACK]))


@app.command("books", help="Descarga el link que ya tienes de un libro.")
def books() -> None:
    """Inserta el link ya resuelto de un libro."""
    _insert_book()


def _run_kind(choice: int | None) -> None:
    """Arranca el flujo de pegado que corresponde a la opcion elegida.

    Args:
        choice: Indice elegido en la lista de `paste`/`movies` (las dos
            listas comparten el orden: pelicula, episodio, temporada,
            libro), o None si el usuario volvio sin elegir.
    """
    if choice == 0:
        _insert_movie()
    elif choice == 1:
        _insert_series(pack=False)
    elif choice == 2:
        _insert_series(pack=True)
    elif choice == 3:
        _insert_book()


def _insert_movie() -> None:
    """Pide titulo + links de una pelicula y la baja/extrae/organiza.

    Mismo camino que usa `run_download_flow` para una pelicula resuelta via
    ad-locker (`download_parts` + `extract_and_organize`, video dentro de su
    propia subcarpeta `Titulo (anio)/`), salteando el paso de abrir el
    navegador porque el link ya lo tiene el usuario.
    """
    title = prompts.ask_text("Título de la película")
    if title is None:
        return
    media = _make_media(title, MediaKind.MOVIE)

    urls = prompts.collect_direct_links(intro=_INSERT_INTRO)
    if not urls:
        return

    settings = get_settings()
    service = DownloadService()
    with prompts.console.status("[info]Buscando el nombre de la carpeta…[/info]"):
        folder_name = service.resolve_folder_name(media)

    completed: dict[int, Path] = {}
    with cli_download.download_tracker().begin(media, "links pegados", urls, settings.movies_dir / folder_name) as job:

        def try_download_parts() -> list[Path]:
            with prompts.progress_bar() as progress:
                return service.download_parts(
                    media,
                    urls,
                    settings.movies_dir,
                    folder_name=folder_name,
                    progress_factory=job.wrap_factory(part_progress_factory(progress)),
                    completed=completed,
                )

        saved_paths = run_with_retry(try_download_parts, description=title, on_error=job.note)
        if saved_paths is None:
            job.gave_up()
            return
        parts = f"{len(saved_paths)} partes" if len(saved_paths) > 1 else "1 archivo"
        prompts.console.print(
            f"[pista]Descarga completa ({parts}) en {escape(str(settings.movies_dir / folder_name))}[/pista]"
        )

        job.extracting()
        with prompts.console.status("[info]Descomprimiendo…[/info]"):
            try:
                video_path = service.extract_and_organize(folder_name, settings.movies_dir)
            except ExtractionError as exc:
                job.failed(f"no se pudo descomprimir: {exc}")
                prompts.console.print(
                    f"[error]No se pudo descomprimir solo ({escape(str(exc))}).[/error]\n"
                    f'[pista]Puedes hacerlo a mano: cd "{escape(str(settings.movies_dir / folder_name))}" && '
                    f"unrar x -pzonaleros *.rar[/pista]"
                )
                return

        if video_path:
            job.complete(video_path)
            prompts.console.print(f"[exito]✔ Listo:[/exito] {escape(str(video_path))}")
        else:
            job.failed("no apareció un video reconocible en lo descargado")


def _insert_series(pack: bool) -> None:
    """Pide titulo y temporada de una serie y deriva a pack completo o episodio suelto.

    Args:
        pack: True para una temporada completa (un link por episodio), False
            para un episodio suelto (uno o mas links, partes de ese episodio).
    """
    series_title = prompts.ask_text("Título de la serie")
    if series_title is None:
        return
    season = prompts.ask_number("Número de temporada")
    if season is None:
        return

    if pack:
        start_episode = prompts.ask_number("Número del primer episodio que vas a pegar", default=1)
        if start_episode is not None:
            _insert_season_pack(series_title, season, start_episode)
        return

    episode = prompts.ask_number("Número de episodio")
    if episode is not None:
        _insert_single_episode(series_title, season, episode)


def _insert_season_pack(series_title: str, season: int, start_episode: int) -> None:
    """Pide un link por episodio (en orden) y baja/extrae la temporada entera.

    Reusa `download_and_extract_episode` (`cli/download.py`) por episodio,
    igual que `_download_season_packs_batch` — cada link es el .rar completo
    de un episodio, no una parte de un archivo mas grande.

    Args:
        series_title: Titulo de la serie.
        season: Numero de temporada.
        start_episode: Numero del primer episodio pegado.
    """
    urls = prompts.collect_direct_links(
        intro=(
            f"Pega un link por episodio, en orden (el primero es el episodio {start_episode}).\n"
            "[pista]No hace falta que el nombre traiga el número de episodio: "
            "se numeran en el orden en que los pegues.[/pista]"
        )
    )
    if not urls:
        return

    settings = get_settings()
    service = DownloadService()
    season_dir = settings.series_dir / sanitize_filename(series_title) / season_folder_name(season)
    media = _make_media(f"{series_title} - Temporada {season}", MediaKind.SERIES)

    for index, url in enumerate(urls, start=start_episode):
        stem = sanitize_filename(f"{series_title} - S{season:02d}E{index:02d}")
        download_and_extract_episode(service, media, [url], season_dir, stem)


def _insert_single_episode(series_title: str, season: int, episode: int) -> None:
    """Pide uno o mas links (partes) de un unico episodio y lo baja/extrae.

    Args:
        series_title: Titulo de la serie.
        season: Numero de temporada.
        episode: Numero de episodio.
    """
    urls = prompts.collect_direct_links(intro=_INSERT_INTRO)
    if not urls:
        return

    settings = get_settings()
    service = DownloadService()
    season_dir = settings.series_dir / sanitize_filename(series_title) / season_folder_name(season)
    stem = sanitize_filename(f"{series_title} - S{season:02d}E{episode:02d}")
    media = _make_media(f"{series_title} S{season:02d}E{episode:02d}", MediaKind.SERIES)

    download_and_extract_episode(service, media, urls, season_dir, stem)


def _insert_book() -> None:
    """Pide titulo + link de un libro y lo baja (sin extraer, un ebook no viene rarrado).

    Usa `download_parts` (no `DownloadService.download` directo) para
    heredar la resolucion de paginas de Mediafire a su link directo — a
    diferencia de pelicula/serie, no hace falta una subcarpeta por libro
    (los bajados via lectulandia tampoco la tienen), asi que `folder_name`
    se fuerza al titulo sanitizado en vez de dejar que `download_parts`
    intente resolverlo via IMDb (no tiene sentido para un libro).
    """
    title = prompts.ask_text("Título del libro")
    if title is None:
        return
    urls = prompts.collect_direct_links(intro=_INSERT_INTRO)
    if not urls:
        return
    if len(urls) > 1:
        prompts.console.print("[aviso]Un libro viene en un solo archivo: se usa solo el primer link.[/aviso]")
        urls = urls[:1]

    settings = get_settings()
    service = DownloadService()
    media = _make_media(title, MediaKind.BOOK)
    folder_name = sanitize_filename(title)

    with cli_download.download_tracker().begin(media, "link pegado", urls, settings.books_dir / folder_name) as job:

        def try_download_parts() -> list[Path]:
            with prompts.progress_bar() as progress:
                return service.download_parts(
                    media,
                    urls,
                    settings.books_dir,
                    folder_name=folder_name,
                    progress_factory=job.wrap_factory(part_progress_factory(progress)),
                )

        saved_paths = run_with_retry(try_download_parts, description=title, on_error=job.note)
        if saved_paths:
            job.complete(saved_paths[0])
            prompts.console.print(f"[exito]✔ Guardado en[/exito] {escape(str(saved_paths[0]))}")
        else:
            job.gave_up()
