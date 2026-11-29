import re
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

import typer
from rich.markup import escape
from rich.progress import Progress

from misflix.config.settings import get_settings
from misflix.core.models import BOOK_KINDS, MOVIE_KINDS, DownloadOption, Media, MediaKind
from misflix.core.ports import ProgressCallback, SeriesProvider, SourceProvider
from misflix.core.services.download_service import (
    LINK_ERRORS,
    DownloadService,
    DownloadTracker,
    ExtractionError,
    ProgressFactory,
    TrackedDownload,
    describe_link_error,
    group_episodes_by_season,
    is_mediafire_url,
    is_zpaste_url,
    open_database,
    parse_episode_code,
    sanitize_filename,
    season_folder_name,
)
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


def _fixed_progress_factory(callback: ProgressCallback) -> ProgressFactory:
    """Adapta un callback ya creado a la firma de `ProgressFactory`.

    Para cuando `download_parts` se llama con una sola url dentro de un loop
    que ya gestiona su propia tarea de progreso (ver
    `_download_season_packs_batch`), en vez de dejar que `download_parts`
    cree una tarea nueva por parte.

    Args:
        callback: Callback de progreso ya creado.

    Returns:
        Fabrica que ignora `(indice, total)` y siempre devuelve `callback`.
    """
    return lambda index, total: callback


def _try_resolve_without_browser(provider: SourceProvider, option: DownloadOption) -> list[str] | None:
    """Prueba resolver `option.url` sin abrir el navegador.

    zona-leros ya decodifica su ad-locker al armar las opciones (ver
    `decode_adlocker_url` en `providers/zona_leros.py`), asi que `option.url`
    suele ser el destino real: si es Mediafire, ya es el link buscado; si es
    un paste de zpaste, exige un Turnstile en el navegador si o si y no vale
    la pena probarlo. Solo si quedo otra cosa (ej. un link del ad-locker que
    no se pudo decodificar) se prueba un GET directo, que a veces es una
    cadena de redirects hasta Mediafire sin ningun desafio de por medio
    (verificado en vivo) — `CloudflareHttpClient.try_get` no escala a abrir
    el navegador si sale desafiado, asi que esto nunca dispara el paso manual
    por su cuenta.

    Args:
        provider: Provider que resolvio `option` (debe tener un atributo
            `http` con `try_get` para el GET de prueba; si no, se asume que
            hace falta el paso manual).
        option: Opcion `opens_externally` a intentar resolver.

    Returns:
        Una lista de un solo url (el link directo de Mediafire), o None si
        no se pudo resolver sin navegador (ahi si hace falta el navegador).
    """
    if is_mediafire_url(option.url):
        return [option.url]
    if is_zpaste_url(option.url):
        return None

    http = getattr(provider, "http", None)
    try_get = getattr(http, "try_get", None)
    if try_get is None:
        return None

    response = try_get(option.url)
    if response is None:
        return None

    final_url = str(response.url)
    return [final_url] if is_mediafire_url(final_url) else None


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


_URL_EPISODE_CODE_RE = re.compile(r"[Ss](\d{1,2})[Ee](\d{1,2})")


def _parse_code_from_url(url: str) -> tuple[int, int] | None:
    """Extrae el codigo de temporada/episodio de la url de un archivo.

    Asi vienen nombrados los packs de temporada de zona-leros, donde cada
    url es el .rar completo de un episodio, no un volumen mas de un archivo
    mas grande.

    Args:
        url: Url del archivo, ej. ".../RCKYMRTS01E01_ZL.rar/file".

    Returns:
        `(temporada, episodio)`, o None si la url no trae ese codigo.
    """
    match = _URL_EPISODE_CODE_RE.search(url)
    return (int(match.group(1)), int(match.group(2))) if match else None


def extract_and_flatten(service: DownloadService, stem: str, dest_dir: Path) -> Path | None:
    """Extrae el .rar bajado en `dest_dir/<stem>` y deja el video en `dest_dir`.

    Mediafire a veces sirve el video ya sin comprimir (`extract_and_organize`
    reconoce ese caso tambien). `extract_and_organize` nombra el video igual
    que la carpeta que lo contiene, asi que esto lo mueve un nivel hacia
    arriba (a la raiz de `dest_dir`) y borra la subcarpeta ya vacia.

    Args:
        service: Servicio con el que extraer/organizar.
        stem: Carpeta (bajo `dest_dir`) donde se bajo el archivo, y nombre
            de archivo a usar para el video.
        dest_dir: Carpeta donde debe quedar el video ya organizado.

    Returns:
        La ruta final del video, o None si no se encontro ninguno
        reconocible (con lo que se haya bajado intacto, para revisar a
        mano) o si la extraccion fallo (se avisa al usuario con el comando
        para hacerlo a mano).
    """
    try:
        video_path = service.extract_and_organize(stem, dest_dir)
    except ExtractionError as exc:
        prompts.console.print(
            f"[error]No se pudo extraer {escape(stem)} ({escape(str(exc))}).[/error]\n"
            f'[pista]Puedes hacerlo a mano: cd "{escape(str(dest_dir / stem))}" && unrar x -pzonaleros *.rar[/pista]'
        )
        return None

    if not video_path:
        prompts.console.print(f"[aviso]{escape(stem)}: no se encontró un video reconocible.[/aviso]")
        return None

    final_path = dest_dir / video_path.name
    if video_path != final_path:
        video_path.rename(final_path)
    try:
        video_path.parent.rmdir()
    except OSError:
        pass
    return final_path


def download_and_extract_episode(
    service: DownloadService, media: Media, urls: list[str], dest_dir: Path, stem: str
) -> Path | None:
    """Baja uno o mas links de un unico episodio y lo deja extraido/organizado.

    Con su propia barra de progreso (una por episodio, no compartida con
    otros items del lote). A diferencia del camino de pelicula
    (`DownloadService.extract_and_organize`, que deja el video dentro de su
    propia subcarpeta), aca se aplana un nivel (`extract_and_flatten`)
    porque un episodio no tiene subcarpeta propia — termina directo en
    `dest_dir` (la carpeta de la temporada). Usado tanto por
    `_download_episodes_batch` (episodio scrapeado de un provider) como por
    `cli/links.py` (episodio insertado a mano).

    Args:
        service: Servicio con el que bajar/extraer.
        media: Media al que pertenecen `urls` (usado por `download_parts`
            para nombrar la descarga si hace falta).
        urls: Uno o mas links (partes) de este unico episodio.
        dest_dir: Carpeta de la temporada donde debe quedar el video.
        stem: Nombre de archivo (sin extension) del episodio.

    Returns:
        La ruta final del video, o None si se salteo (link caido y el
        usuario declino reintentar) o no se encontro un video reconocible.
    """
    completed: dict[int, Path] = {}
    with download_tracker().begin(replace(media, title=stem), "", urls, dest_dir) as job:

        def try_download_parts() -> list[Path]:
            with prompts.progress_bar() as progress:
                return service.download_parts(
                    media,
                    urls,
                    dest_dir,
                    folder_name=stem,
                    progress_factory=job.wrap_factory(part_progress_factory(progress)),
                    completed=completed,
                )

        result = run_with_retry(try_download_parts, description=stem, on_error=job.note)
        if result is None:
            job.gave_up()
            prompts.console.print(f"[aviso]{escape(stem)}: se salta.[/aviso]")
            return None

        job.extracting()
        with prompts.console.status("[info]Descomprimiendo…[/info]"):
            final_path = extract_and_flatten(service, stem, dest_dir)

        if final_path:
            job.complete(final_path)
            prompts.console.print(f"[exito]✔ Listo:[/exito] {escape(str(final_path))}")
        else:
            job.failed("no se pudo descomprimir o no apareció un video reconocible")
        return final_path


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


def _download_season_packs_batch(provider: SeriesProvider, series: Media, seasons: list[int]) -> None:
    """Descarga uno o mas packs de temporada completa.

    Descarga uno atras del otro sin volver a preguntar nada salvo, cuando
    hay mas de uno, si arrancar. El ad-locker exige un Turnstile fresco por
    pagina, asi que el paso manual (abrir navegador, pegar links) sigue
    siendo por temporada — pero la pagina resultante lista un .rar
    independiente por episodio, no un unico archivo partido en volumenes,
    asi que cada uno se baja y se extrae por separado (ver el comentario mas
    abajo) y terminan en
    `<series_dir>/<Serie>/Season NN/<Serie> - SxxEyy.ext` — el mismo lugar
    donde caeria un episodio bajado suelto. Una temporada ya completa (todos
    sus episodios ya bajados en una corrida anterior) se salta *antes* de
    abrir el navegador — ver el chequeo contra `provider.get_episodes` mas
    abajo; una temporada a medias sigue abriendo el navegador una vez (no
    hay forma de evitarlo, el Turnstile es por pagina) pero salta los
    episodios individuales ya hechos dentro de ese loop. Un Ctrl+C corta
    prolijo en vez de propagarse.

    Args:
        provider: Provider que resolvio `series`.
        series: Media de la ficha de la serie.
        seasons: Numeros de temporada a descargar, en orden.
    """
    try:
        _download_season_packs_batch_body(provider, series, seasons)
    except KeyboardInterrupt:
        prompts.console.print(
            "\n[aviso]Descarga interrumpida. Lo que ya se bajó queda guardado: "
            "vuelve a elegir lo mismo para seguir donde quedaste.[/aviso]"
        )


def _download_season_packs_batch_body(provider: SeriesProvider, series: Media, seasons: list[int]) -> None:
    """Cuerpo de `_download_season_packs_batch`, separado para envolverlo en un try/except Ctrl+C."""
    if len(seasons) > 1 and not prompts.confirm_batch_download(len(seasons), unit="temporadas"):
        return

    settings = get_settings()
    service = DownloadService()
    series_dir = settings.series_dir / sanitize_filename(series.title)
    preferred_host: str | None = None

    # No hay forma de saber si una temporada ya esta completa sin conocer
    # cuantos episodios tiene — get_episodes es un scrape normal (no pasa
    # por el ad-locker/Cloudflare), asi que se puede pedir una sola vez acá
    # y comparar contra el disco antes de abrir el navegador por nada.
    episodes_by_season = group_episodes_by_season(provider.get_episodes(series))

    for index, season_number in enumerate(seasons, start=1):
        season_media = Media(
            id=f"{series.id}:season-{season_number}",
            title=f"{series.title} - Temporada {season_number}",
            kind=MediaKind.SERIES,
            source=series.source,
            page_url=series.page_url,
        )
        if len(seasons) > 1:
            prompts.console.rule(f"Temporada {index}/{len(seasons)}: {season_media.title}")

        folder_name = season_folder_name(season_number)
        season_dir = series_dir / folder_name

        expected_episodes = episodes_by_season.get(season_number, [])
        if expected_episodes and all(
            service.already_downloaded(season_dir, service.resolve_episode_stem(series.title, episode.title))
            for episode in expected_episodes
        ):
            prompts.console.print(
                f"[pista]Temporada {season_number}: ya completa ({len(expected_episodes)} episodios), se salta.[/pista]"
            )
            continue

        options = provider.get_season_download_options(series, season_number)
        if not options:
            prompts.console.print("[aviso]Sin opciones de descarga, se salta.[/aviso]")
            continue

        option = None
        if preferred_host:
            option = next((o for o in options if prompts.option_host(o) == preferred_host), None)
        if option is None:
            option = prompts.choose_option(options)
        if option is None:
            prompts.console.print(f"[aviso]Temporada {season_number}: se salta.[/aviso]")
            continue
        preferred_host = prompts.option_host(option)

        if not option.opens_externally:
            if option.extension and (series_dir / f"{folder_name}{option.extension}").exists():
                prompts.console.print(f"[pista]Temporada {season_number}: ya descargada, se salta.[/pista]")
                continue

            with download_tracker().begin(season_media, option.label, [option.url], series_dir) as job:

                def try_download_season(
                    _option: DownloadOption = option,
                    _season_media: Media = season_media,
                    _folder_name: str = folder_name,
                    _job: TrackedDownload = job,
                ) -> Path | None:
                    with prompts.progress_bar() as progress:
                        on_progress = _job.wrap_callback(progress_callback(progress, _folder_name))
                        return service.download(
                            _season_media, _option, series_dir, filename_stem=_folder_name, on_progress=on_progress
                        )

                dest_path = run_with_retry(
                    try_download_season, description=f"la temporada {season_number}", on_error=job.note
                )
                if dest_path is None:
                    job.gave_up()
                    prompts.console.print(f"[aviso]Temporada {season_number}: se salta.[/aviso]")
                    continue
                job.complete(dest_path)
                prompts.console.print(f"[exito]✔ Guardado en[/exito] {escape(str(dest_path))}")
            continue

        urls = _try_resolve_without_browser(provider, option)
        if urls is None:
            urls = _collect_links_via_browser(service, season_media, option, series_dir)
            if not urls:
                continue
        else:
            prompts.console.print("[pista]Link directo de Mediafire: no hace falta el navegador.[/pista]")

        # Un pack de temporada en zona-leros no es un unico archivo partido en
        # volumenes (a diferencia de una pelicula con >1 link): la pagina del
        # ad-locker lista un .rar independiente y completo por episodio. Tratarlas
        # como partes de un mismo unrar (como con una pelicula) hace que unrar
        # extraiga solo el primer episodio y de por exitosa la extraccion, asi que
        # el resto de los .rar se borran sin haberse extraido nunca — cada url se
        # baja y se extrae por separado en vez de eso.
        with prompts.progress_bar() as progress:
            for url_index, url in enumerate(urls, start=1):
                code = _parse_code_from_url(url)
                episode_number = code[1] if code else url_index
                stem = sanitize_filename(f"{series.title} - S{season_number:02d}E{episode_number:02d}")

                if service.already_downloaded(season_dir, stem):
                    prompts.console.print(f"[pista]{escape(stem)}: ya descargado, se salta.[/pista]")
                    continue

                with download_tracker().begin(
                    replace(season_media, title=stem), option.label, [url], season_dir
                ) as job:

                    def try_download_episode_part(
                        _url: str = url,
                        _url_index: int = url_index,
                        _stem: str = stem,
                        _season_media: Media = season_media,
                        _season_dir: Path = season_dir,
                        _urls: list[str] = urls,
                        _job: TrackedDownload = job,
                    ) -> list[Path]:
                        on_progress = progress_callback(progress, f"Episodio {_url_index}/{len(_urls)}")
                        return service.download_parts(
                            _season_media,
                            [_url],
                            _season_dir,
                            folder_name=_stem,
                            progress_factory=_job.wrap_factory(_fixed_progress_factory(on_progress)),
                        )

                    result = run_with_retry(
                        try_download_episode_part, description=stem, progress=progress, on_error=job.note
                    )
                    if result is None:
                        job.gave_up()
                        prompts.console.print(f"[aviso]{escape(stem)}: se salta.[/aviso]")
                        continue

                    job.extracting()
                    final_path = extract_and_flatten(service, stem, season_dir)
                    if final_path:
                        job.complete(final_path)
                        prompts.console.print(f"[exito]✔ Listo:[/exito] {escape(str(final_path))}")
                    else:
                        job.failed("no se pudo descomprimir o no apareció un video reconocible")


def _download_episodes_batch(
    provider: SourceProvider, series: Media, episodes: list[Media], fetch_bytes: FetchBytes | None
) -> None:
    """Descarga uno o mas episodios sueltos.

    Descarga uno atras del otro, sin volver a preguntar el modo en cada uno
    (salvo, cuando hay mas de uno, confirmar una vez si arrancar). El
    ad-locker exige un Turnstile fresco por pagina, asi que el paso manual
    (abrir navegador, pegar links) no se puede evitar por episodio — esto
    automatiza todo lo demas y deja los videos organizados en
    `<series_dir>/<Serie>/Season NN/<Serie> - SxxEyy.ext`, reusando el
    preferido de servidor (MEGA/MEDIAFIRE) elegido en el primer episodio
    para el resto, cuando este disponible. Tambien es el camino que usa un
    episodio suelto elegido a mano (lote de uno), asi que un episodio
    siempre termina en el mismo lugar sin importar si se pidio uno solo o
    todos de una. Los episodios ya bajados en una corrida anterior se saltan
    solos (sin siquiera resolver su ficha completa), y un Ctrl+C corta
    prolijo en vez de propagarse.

    Args:
        provider: Provider que resolvio `series`/`episodes`.
        series: Media de la ficha de la serie a la que pertenecen.
        episodes: Episodios a descargar (se ordenan por codigo SxE antes de
            arrancar).
        fetch_bytes: Callback para bajar portadas (ver `run_download_flow`).
    """
    try:
        _download_episodes_batch_body(provider, series, episodes, fetch_bytes)
    except KeyboardInterrupt:
        prompts.console.print(
            "\n[aviso]Descarga interrumpida. Lo que ya se bajó queda guardado: "
            "vuelve a elegir lo mismo para seguir donde quedaste.[/aviso]"
        )


def _download_episodes_batch_body(
    provider: SourceProvider, series: Media, episodes: list[Media], fetch_bytes: FetchBytes | None
) -> None:
    """Cuerpo de `_download_episodes_batch`, separado para envolverlo en un try/except Ctrl+C."""
    episodes = sorted(episodes, key=lambda e: parse_episode_code(e.title) or (0, 0))

    if len(episodes) > 1 and not prompts.confirm_batch_download(len(episodes)):
        return

    settings = get_settings()
    service = DownloadService()
    preferred_host: str | None = None

    for index, stub in enumerate(episodes, start=1):
        # El stem/carpeta de un episodio solo dependen de su titulo, ya
        # disponible en el stub liviano (mismo titulo que usa
        # group_episodes_by_season para agrupar) — chequear si ya esta
        # bajado antes de resolver la ficha completa evita, ademas de la
        # descarga, el viaje de red/Cloudflare de un episodio ya hecho.
        stem = service.resolve_episode_stem(series.title, stub.title)
        season_dir = service.resolve_season_dir(series.title, stub.title, settings.series_dir)
        if service.already_downloaded(season_dir, stem):
            prompts.console.print(f"[pista]{escape(stem)}: ya descargado, se salta.[/pista]")
            continue

        episode = provider.get_media(stub.id)
        if len(episodes) > 1:
            prompts.console.rule(f"Episodio {index}/{len(episodes)}: {episode.title}")
        prompts.show_cover(episode, fetch_bytes=fetch_bytes, landscape=True)

        options = provider.get_download_options(episode)
        if not options:
            prompts.console.print("[aviso]Sin opciones de descarga, se salta.[/aviso]")
            continue

        option = None
        if preferred_host:
            option = next((o for o in options if prompts.option_host(o) == preferred_host), None)
        if option is None:
            option = prompts.choose_option(options)
        if option is None:
            prompts.console.print(f"[aviso]{escape(episode.title)}: se salta.[/aviso]")
            continue
        preferred_host = prompts.option_host(option)

        stem = service.resolve_episode_stem(series.title, episode.title)
        season_dir = service.resolve_season_dir(series.title, episode.title, settings.series_dir)

        if not option.opens_externally:
            with download_tracker().begin(replace(episode, title=stem), option.label, [option.url], season_dir) as job:

                def try_download(
                    _option: DownloadOption = option,
                    _episode: Media = episode,
                    _season_dir: Path = season_dir,
                    _stem: str = stem,
                    _job: TrackedDownload = job,
                ) -> Path | None:
                    with prompts.progress_bar() as progress:
                        on_progress = _job.wrap_callback(progress_callback(progress, _stem))
                        return service.download(
                            _episode, _option, _season_dir, filename_stem=_stem, on_progress=on_progress
                        )

                dest_path = run_with_retry(try_download, description=episode.title, on_error=job.note)
                if dest_path is None:
                    job.gave_up()
                    prompts.console.print(f"[aviso]{escape(episode.title)}: se salta.[/aviso]")
                    continue
                job.complete(dest_path)
                prompts.console.print(f"[exito]✔ Guardado en[/exito] {escape(str(dest_path))}")
            continue

        urls = _try_resolve_without_browser(provider, option)
        if urls is None:
            urls = _collect_links_via_browser(service, episode, option, season_dir)
            if not urls:
                continue
        else:
            prompts.console.print("[pista]Link directo de Mediafire: no hace falta el navegador.[/pista]")

        download_and_extract_episode(service, episode, urls, season_dir, stem)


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
