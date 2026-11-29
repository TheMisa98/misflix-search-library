from __future__ import annotations

import re
import select
import sys
import time
from collections.abc import Callable
from pathlib import Path

from rich.markup import escape
from rich.panel import Panel
from rich.progress import BarColumn, DownloadColumn, Progress, TimeRemainingColumn, TransferSpeedColumn
from rich.table import Table

from misflix.core.models import Author, DownloadOption, Media, MediaKind
from misflix.infra.filesystem import part_number
from misflix.ui.image_render import Card, CoverRenderer, FetchBytes
from misflix.ui.labels import kind_label
from misflix.ui.theme import console

_URL_RE = re.compile(r"https?://\S+")
_LABEL_RE = re.compile(r"^(?P<host>\S+)(?:\s*\((?P<quality>.+)\))?$")
_HOST_COLORS = {"MEGA": "host.mega", "MEDIAFIRE": "host.mediafire"}
_BRACKETED_PASTE_RE = re.compile(r"\x1b\[20[01]~")
_EPISODE_LABEL_RE = re.compile(r"^(?P<show>.*?)\s*(?P<code>\d+x\d+)$")
_YES = {"s", "si", "sí", "y", "yes"}
_NO = {"n", "no"}


def confirm(question: str, default: bool = True) -> bool:
    """Pregunta sí o no, en español.

    Reemplaza a `typer.confirm`, que muestra `[Y/n]` en inglés y no acepta
    "s"/"sí". Enter elige el valor por defecto, que va en mayúscula en la
    pista (`[S/n]` o `[s/N]`).

    Args:
        question: Pregunta a mostrar, ej. "¿Reintentar la descarga?".
        default: Respuesta si se presiona Enter sin escribir nada.

    Returns:
        True si la respuesta fue sí.
    """
    hint = escape("[S/n]" if default else "[s/N]")
    while True:
        raw = console.input(f"[pregunta]{question}[/pregunta] {hint} ").strip().lower()
        if not raw:
            return default
        if raw in _YES:
            return True
        if raw in _NO:
            return False
        console.print("[error]Responde s (sí) o n (no).[/error]")


def ask_text(question: str) -> str | None:
    """Pide un texto libre; Enter sin escribir nada vuelve atrás.

    Args:
        question: Pregunta a mostrar, ej. "¿Qué película o serie buscas?".

    Returns:
        El texto, sin espacios alrededor, o None si se dejó vacío.
    """
    raw = console.input(f"[pregunta]{question}[/pregunta] [pista](Enter para volver)[/pista] › ").strip()
    return raw or None


def ask_number(question: str, default: int | None = None) -> int | None:
    """Pide un número entero positivo, reintentando hasta que lo sea.

    Reemplaza a `typer.prompt(type=int)`, cuyo error ("is not a valid
    integer") sale en inglés.

    Args:
        question: Pregunta a mostrar, ej. "Número de temporada".
        default: Valor si se presiona Enter sin escribir nada. Sin
            default, Enter vuelve atrás.

    Returns:
        El número, el default si se dejó vacío, o None si se dejó vacío y no
        hay default.
    """
    hint = f"Enter = {default}" if default is not None else "Enter para volver"
    while True:
        raw = console.input(f"[pregunta]{question}[/pregunta] [pista]({hint})[/pista] › ").strip()
        if not raw:
            return default
        if raw.isdigit() and int(raw) > 0:
            return int(raw)
        console.print("[error]Escribe un número, por ejemplo 3.[/error]")


def choose_from_list(title: str, labels: list[str], back_label: str = "volver") -> int | None:
    """Muestra `labels` numeradas y pide elegir una.

    Args:
        title: Título de la lista, ej. "¿Qué quieres hacer?".
        labels: Opciones a mostrar, en orden.
        back_label: Qué hace Enter sin elegir nada (ej. "salir").

    Returns:
        El índice (0-based) elegido, o None si se presionó Enter.
    """
    table = Table(title=title, border_style="borde", header_style="encabezado", show_header=False)
    table.add_column("#", justify="right", style="numero", no_wrap=True)
    table.add_column("Opción")
    for i, label in enumerate(labels, start=1):
        table.add_row(str(i), label)
    console.print(table)

    choice = _prompt_choice("Elige una opción", len(labels), back_label=back_label)
    return None if choice is None else choice - 1


def show_cover(media: Media, fetch_bytes: FetchBytes | None = None, landscape: bool = False) -> None:
    """Muestra la ficha y portada de `media`.

    El titulo va en el borde del panel (`title=`, centrado — el mismo estilo
    que el panel de sinopsis, mas abajo) en vez de como primera linea del
    cuerpo. La sinopsis (si la hay) se imprime aparte, despues de la
    portada, en vez de ir dentro del panel que ancla la imagen: ese panel
    necesita un ancho fijo para que `render_grid` pueda calcular en que fila
    poner la portada (ver su docstring — la imagen queda clavada a esa fila,
    no hace scroll como el texto), asi que una sinopsis larga ahi adentro se
    envuelve en muchas lineas angostas y empuja la imagen mucho mas abajo de
    lo que en verdad hace falta, a veces mas alla de lo que entra en
    pantalla (verificado en vivo: la portada terminaba mal ubicada).
    Imprimirla despues, a todo el ancho de la consola, evita ese
    acoplamiento del todo. Panel y portada van centrados en el ancho de la
    terminal (`centered=True`, ver `render_grid`) en vez de pegados al
    margen izquierdo, ya que aca siempre es una unica card — y ese ancho fijo
    se calcula a partir de la terminal real (`console.size.width`) en vez de
    usar el `card_width` angosto pensado para la grilla de 2 columnas de
    `views.show_results`: con ese angosto, un titulo largo quedaba cortado a
    la mitad en el borde del panel en vez de envolverse o mostrarse entero
    (verificado en vivo).

    Args:
        media: Media a mostrar.
        fetch_bytes: Callback para bajar la portada, si el provider la
            necesita (ver `cli/search.py`/`cli/download.py`).
        landscape: True para la portada de un episodio suelto: a diferencia
            de una pelicula/serie (poster vertical, ~2:3), zona-leros usa
            ahi una miniatura tipo screenshot horizontal (~3:2 — verificado
            contra el sitio real: 307x207 para un episodio vs. 400x570 para
            una serie). Meter las dos formas en la misma caja vertical le
            queda mal a una de las dos, asi que la caja de un episodio es
            mas ancha que alta en vez de al reves.
    """
    title = escape(f"{media.title} ({media.year})" if media.year else media.title)
    body = f"[pista]{escape(media.author)}[/pista]\n" if media.author else ""
    body += f"[pista]{kind_label(media.kind)} · {media.source}[/pista]"
    panel = Panel(body, title=title, border_style="borde", expand=False)
    card_width = max(20, console.size.width - 4)

    if not media.cover_url:
        console.print(panel, justify="center")
    else:
        card = Card(panel, media.cover_url, fetch_bytes)
        if landscape:
            CoverRenderer().render_grid(
                [card], columns=1, card_width=card_width, image_width=32, image_height=10, centered=True
            )
        else:
            CoverRenderer().render_grid([card], columns=1, card_width=card_width, centered=True)

    if media.synopsis:
        console.print(Panel(media.synopsis, title="Sinopsis", border_style="borde", expand=False), justify="center")


def choose_option(options: list[DownloadOption], kind: MediaKind | None = None) -> DownloadOption | None:
    """Muestra `options` en una tabla y pide elegir una.

    Un libro no tiene servidor/calidad/tamaño que mostrar (lectulandia solo
    ofrece un formato por boton, ya resuelto a antupload — ver
    `providers/lectulandia.py`), asi que para `MediaKind.BOOK` la tabla se
    reduce a "#"/"Formato" en vez de reusar las columnas pensadas para
    pelicula/serie. Con una sola opcion no hay nada que elegir: se avisa
    cual es y se usa directo.

    Args:
        options: Opciones de descarga a mostrar.
        kind: Tipo de media al que pertenecen `options`, para elegir el
            formato de tabla. None (peliculas/series, el caso de siempre)
            usa la tabla con servidor/calidad/tamaño.

    Returns:
        La opcion elegida, o None si el usuario presiono Enter para volver.
    """
    if len(options) == 1:
        console.print(f"[pista]Única opción disponible: {escape(options[0].label)}[/pista]")
        return options[0]

    if kind == MediaKind.BOOK:
        table = Table(border_style="borde", header_style="encabezado")
        table.add_column("#", justify="right", style="numero", no_wrap=True)
        table.add_column("Formato")
        for i, option in enumerate(options, start=1):
            table.add_row(str(i), escape(option.label))
        console.print(table)
        choice = _prompt_choice("Elige un formato", len(options))
        return None if choice is None else options[choice - 1]

    table = Table(border_style="borde", header_style="encabezado")
    table.add_column("#", justify="right", style="numero", no_wrap=True)
    table.add_column("Servidor")
    table.add_column("Calidad", style="secundario")
    table.add_column("Tamaño", justify="right", style="tamano")

    for i, option in enumerate(options, start=1):
        match = _LABEL_RE.match(option.label)
        host = match.group("host") if match else option.label
        quality = (match.group("quality") if match else None) or "-"
        color = _HOST_COLORS.get(host.upper())
        host_text = f"[{color}]{escape(host)}[/{color}]" if color else escape(host)
        table.add_row(str(i), host_text, escape(quality), _format_size(option.size_bytes))

    console.print(table)
    choice = _prompt_choice("Elige una opción", len(options))
    return None if choice is None else options[choice - 1]


def choose_episode(episodes: list[Media]) -> Media | None:
    """Muestra `episodes` en una tabla y pide elegir uno.

    Args:
        episodes: Episodios a mostrar.

    Returns:
        El episodio elegido, o None si el usuario presiono Enter para volver.
    """
    table = Table(title="Episodios", border_style="borde", header_style="encabezado")
    table.add_column("#", justify="right", style="numero", no_wrap=True)
    table.add_column("Capítulo", style="secundario", no_wrap=True)
    table.add_column("Serie")

    for i, episode in enumerate(episodes, start=1):
        match = _EPISODE_LABEL_RE.match(episode.title)
        show, code = (match.group("show"), match.group("code")) if match else (episode.title, "-")
        table.add_row(str(i), escape(code), escape(show))

    console.print(table)
    choice = _prompt_choice("Elige un episodio", len(episodes))
    return None if choice is None else episodes[choice - 1]


def choose_author(authors: list[Author]) -> Author | None:
    """Muestra `authors` en una tabla y pide elegir uno.

    Args:
        authors: Autores emparejados por la busqueda (ver
            `SearchService.search_authors`).

    Returns:
        El autor elegido, o None si el usuario presiono Enter para volver.
    """
    table = Table(title="Autores encontrados", border_style="borde", header_style="encabezado")
    table.add_column("#", justify="right", style="numero", no_wrap=True)
    table.add_column("Autor", style="secundario")
    table.add_column("Repo", style="pista")

    for i, author in enumerate(authors, start=1):
        table.add_row(str(i), escape(author.name), escape(author.source))

    console.print(table)
    choice = _prompt_choice("Elige un autor", len(authors))
    return None if choice is None else authors[choice - 1]


_SERIES_MODE_LABELS = {
    "season_pack": "Una temporada completa (pack armado por el sitio)",
    "all_season_packs": "Todas las temporadas (packs completos)",
    "season_batch": "Todos los episodios de una temporada, uno por uno",
    "series_batch": "Toda la serie, episodio por episodio",
    "episode": "Un episodio suelto",
}


def choose_series_mode(seasons_with_packs: list[int]) -> str | None:
    """Pregunta como descargar una serie.

    `season_pack` (el .rar de una temporada ya armado por el repo) solo se
    ofrece si `seasons_with_packs` no esta vacia, y `all_season_packs`
    (todas esas temporadas, una atras de la otra) solo si hay mas de una —
    con una sola temporada con pack ya es lo mismo que `season_pack`. Las
    opciones "por episodio" (que descargan uno por uno, ya que estos sitios
    exigen resolver un captcha nuevo por cada pagina) siempre estan
    disponibles, sea cual sea el repo.

    Args:
        seasons_with_packs: Numeros de temporada que tienen un pack
            completo (ver `SeriesProvider.get_seasons`).

    Returns:
        Uno de `'season_pack'`, `'all_season_packs'`, `'season_batch'`,
        `'series_batch'` o `'episode'`, o None si el usuario presiono Enter
        para volver.
    """
    modes = []
    if seasons_with_packs:
        modes.append("season_pack")
        if len(seasons_with_packs) > 1:
            modes.append("all_season_packs")
    modes += ["season_batch", "series_batch", "episode"]

    choice = choose_from_list("¿Cómo quieres descargar esta serie?", [_SERIES_MODE_LABELS[mode] for mode in modes])
    return None if choice is None else modes[choice]


def confirm_batch_download(count: int, unit: str = "episodios") -> bool:
    """Pregunta, una unica vez, si arrancar un lote de `count` items.

    El Turnstile del ad-locker es fresco por pagina, asi que cada item va a
    necesitar su propio paso manual en el navegador (abrir, resolver, pegar
    links) — pero no hace falta reconfirmar eso en cada elemento del lote.

    Args:
        count: Cantidad de items a procesar.
        unit: Sustantivo a mostrar (ej. "episodios", "temporadas").

    Returns:
        True si el usuario confirmo arrancar.
    """
    console.print(
        Panel(
            f"Se van a procesar {count} {unit}, uno por uno.\n"
            "[pista]Para cada uno se abre el navegador: completa la verificación y misflix "
            "toma los links y sigue solo con el siguiente.[/pista]",
            title="Descarga en lote",
            border_style="borde.aviso",
            expand=False,
        )
    )
    return confirm("¿Empezar?", default=True)


def option_host(option: DownloadOption) -> str:
    """Nombre de servidor de `option`, sin la calidad entre parentesis.

    Permite reusar la misma preferencia de servidor entre varios episodios
    de un lote sin volver a preguntar en cada uno.

    Args:
        option: Opcion cuya etiqueta (ej. "MEGA (1080p)") inspeccionar.

    Returns:
        El nombre de servidor en mayusculas, ej. "MEGA".
    """
    match = _LABEL_RE.match(option.label)
    return (match.group("host") if match else option.label).upper()


def choose_season(seasons: list[int]) -> int | None:
    """Muestra `seasons` en una tabla y pide elegir una.

    Con una sola temporada no hay nada que elegir: se avisa y se usa directo.

    Args:
        seasons: Numeros de temporada a mostrar.

    Returns:
        El numero de temporada elegido, o None si el usuario presiono Enter
        para volver.
    """
    if len(seasons) == 1:
        console.print(f"[pista]Única temporada disponible: {seasons[0]}[/pista]")
        return seasons[0]

    table = Table(title="Temporadas disponibles", border_style="borde", header_style="encabezado")
    table.add_column("#", justify="right", style="numero", no_wrap=True)
    table.add_column("Temporada", style="secundario")

    for i, season in enumerate(seasons, start=1):
        table.add_row(str(i), f"Temporada {season}")

    console.print(table)
    choice = _prompt_choice("Elige una temporada", len(seasons))
    return None if choice is None else seasons[choice - 1]


def _prompt_choice(label: str, count: int, back_label: str = "volver") -> int | None:
    """Pide un numero entre 1 y `count`, reintentando hasta que sea valido.

    Enter sin escribir nada sale de la lista (vuelve al paso anterior): antes
    la unica salida era Ctrl+C, que cortaba el comando entero.

    Args:
        label: Texto del prompt.
        count: Cantidad de opciones disponibles.
        back_label: Que hace Enter, para la pista del prompt (ej. "salir").

    Returns:
        El numero elegido (1-based), o None si se presiono Enter.
    """
    while True:
        raw = console.input(f"[pregunta]{label}[/pregunta] [pista](1-{count}, Enter para {back_label})[/pista] › ")
        raw = raw.strip()
        if not raw:
            return None
        if raw.isdigit() and 1 <= int(raw) <= count:
            return int(raw)
        console.print(f"[error]Escribe un número del 1 al {count}, o deja vacío para {back_label}.[/error]")


def _format_size(size_bytes: int | None) -> str:
    """Formatea un tamaño en bytes de forma legible (ej. "1.2 GB").

    Args:
        size_bytes: Tamaño en bytes, o None si se desconoce.

    Returns:
        El tamaño formateado, o "-" si `size_bytes` es None.
    """
    if size_bytes is None:
        return "-"
    size = float(size_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


def confirm_download(media: Media, option: DownloadOption, dest_dir: Path) -> bool:
    """Pide confirmar la descarga directa de `option`.

    Args:
        media: Media al que pertenece la opcion.
        option: Opcion a descargar.
        dest_dir: Carpeta destino a mostrar.

    Returns:
        True si el usuario confirmo.
    """
    body = (
        f"[bold]{escape(media.title)}[/bold] · {escape(option.label)}\n[pista]Destino: {escape(str(dest_dir))}[/pista]"
    )
    console.print(Panel(body, title="Confirmar descarga", border_style="borde", expand=False))
    return confirm("¿Descargar?")


def confirm_open_externally(media: Media, option: DownloadOption) -> bool:
    """Pide confirmar abrir `option` en el navegador para resolverla a mano.

    Args:
        media: Media al que pertenece la opcion.
        option: Opcion `opens_externally` a abrir.

    Returns:
        True si el usuario confirmo.
    """
    body = (
        f"[bold]{escape(media.title)}[/bold] · {escape(option.label)}\n"
        "[pista]Se abrirá en tu navegador para que completes la verificación; "
        "los links los toma misflix solo.[/pista]"
    )
    console.print(Panel(body, title="Abrir en el navegador", border_style="borde.aviso", expand=False))
    return confirm("¿Abrir el navegador?")


def _read_buffered_line() -> str | None:
    """Lee una linea de stdin solo si ya esta lista, sin bloquear.

    `select` sobre una terminal en modo canonico devuelve "listo" recien
    cuando el driver de la tty ya tiene una linea completa en su cola — asi
    que esto detecta exactamente las lineas que llegaron pegadas junto con
    la anterior, sin arriesgarse a bloquear leyendo de mas.

    Returns:
        La linea leida, o None si no hay ninguna esperando todavia.
    """
    if not sys.stdin.isatty():
        return None
    ready, _, _ = select.select([sys.stdin], [], [], 0)
    return sys.stdin.readline() if ready else None


def _parse_pasted_links(raw_lines: list[str]) -> list[str]:
    """Extrae, dedupe y ordena por numero de parte los links de `raw_lines`.

    Args:
        raw_lines: Lineas crudas tal como se pegaron (pueden traer texto
            alrededor de cada url, y el mismo link repetido mas de una vez).

    Returns:
        Los links detectados, en orden de parte (los que no traen numero de
        parte van al final, en el orden en que se pegaron). Vacio si no se
        detecto ningun link valido.
    """
    seen: set[str] = set()
    urls: list[str] = []
    for match in _URL_RE.findall("\n".join(raw_lines)):
        url = match.rstrip(").,;\"'")
        if url not in seen:
            seen.add(url)
            urls.append(url)

    urls.sort(key=lambda u: (part_number(u) is None, part_number(u) or 0))
    return urls


def _collect_raw_paste_lines() -> list[str]:
    """Lee lineas pegadas por el usuario hasta una linea en blanco.

    Returns:
        Las lineas crudas tal como se pegaron (posiblemente vacia, si el
        usuario dejo la primera linea en blanco de una).
    """
    # Kitty envuelve los pegados con marcadores de "bracketed paste"; si no se
    # desactiva, un paste de varias lineas de un tiron deja basura mezclada entre
    # medio (prompts repetidos, lineas cortadas). Se desactiva mientras leemos.
    sys.stdout.write("\x1b[?2004l")
    sys.stdout.flush()
    try:
        raw_lines: list[str] = []
        while True:
            # Un paste de varias lineas de un tiron llega al buffer de la terminal
            # entero, no de a una: si despues de la primera linea ya hay otra lista
            # para leer sin bloquear, es que vino pegada junto con la anterior, asi
            # que se lee directo (sin volver a imprimir el prompt) para evitar el
            # amontonamiento de "›" que se ve si se reimprime uno por cada linea.
            buffered = _read_buffered_line() if raw_lines else None
            line = buffered if buffered is not None else console.input("[exito]›[/exito] ")
            line = _BRACKETED_PASTE_RE.sub("", line).rstrip("\n")
            if not line.strip():
                break
            raw_lines.append(line)
    finally:
        sys.stdout.write("\x1b[?2004h")
        sys.stdout.flush()
    return raw_lines


_DEFAULT_LINKS_INTRO = (
    "Vuelve al navegador, completa la verificación y copia los links de descarga "
    "que te muestre (MEGA, Mediafire, etc.).\n"
    "[pista]Puedes pegarlos todos juntos y en cualquier orden: se ordenan solos por el "
    "número de parte (partN) del archivo. Una línea vacía termina; vacía de entrada, cancela.[/pista]"
)


def collect_direct_links(intro: str = _DEFAULT_LINKS_INTRO) -> list[str]:
    """Pide links ya resueltos (a mano en el navegador, o ya guardados de antes).

    Se puede pegar todo de una (varias lineas en un solo paste); los links
    se extraen y ordenan solos por el numero de parte en el nombre de
    archivo (`partN`), si lo tienen. Si se pego algo pero no se reconocio
    ningun link (ej. un paste con basura o un espacio suelto adelante), se
    vuelve a pedir en vez de abortar el flujo de descarga en curso — la
    unica forma de cancelar de una es dejar la primera linea en blanco sin
    haber pegado nada.

    Args:
        intro: Texto del panel de instrucciones. Por defecto describe el
            paso de resolver el ad-locker en el navegador; `cli/links.py` lo
            reemplaza por uno propio ya que ahi no hay ningun navegador de
            por medio — los links ya los tiene el usuario de antes.

    Returns:
        Los links detectados, en orden de parte (los que no traen numero de
        parte van al final, en el orden en que se pegaron). Vacio solo si el
        usuario cancelo (primera linea en blanco sin pegar nada).
    """
    console.print(Panel(intro, title="Pega los links de descarga", border_style="borde.exito", expand=False))

    while True:
        raw_lines = _collect_raw_paste_lines()
        if not raw_lines:
            return []

        urls = _parse_pasted_links(raw_lines)
        if urls:
            break
        console.print(
            "[aviso]No encontré ningún link en lo que pegaste. Prueba de nuevo (una línea vacía cancela).[/aviso]"
        )

    _print_links_table(urls)
    return urls


_BROWSER_LINKS_INTRO = (
    'Completa la verificación en el navegador (la casilla y "Verify & Continue").\n'
    "Misflix toma los links solo en cuanto aparecen: no hace falta copiarlos.\n"
    "[pista]Si no los detecta, presiona Enter para pegarlos a mano (o pégalos aquí directamente).[/pista]"
)


def wait_for_browser_links(
    check: Callable[[], list[str]], timeout: float = 600.0, poll_interval: float = 1.5
) -> list[str] | None:
    """Espera a que los links aparezcan solos en el navegador, sin tener que copiarlos.

    Llama a `check` cada `poll_interval` segundos hasta que devuelva links.
    Mientras tanto, Enter pasa al paso manual (por si el navegador no los
    guardo donde `check` los busca), y un paste con links se toma igual que
    en `collect_direct_links`, por costumbre o por si acaso.

    Args:
        check: Devuelve los links si ya estan disponibles (ej. leidos de la
            cache del navegador), o una lista vacia si todavia no.
        timeout: Segundos maximos de espera antes de rendirse.
        poll_interval: Cada cuanto llamar a `check`, en segundos.

    Returns:
        Los links detectados o pegados, en orden de parte. None si el usuario
        presiono Enter sin pegar nada o se agoto el tiempo: ahi corresponde
        pedirlos a mano con `collect_direct_links`.
    """
    console.print(Panel(_BROWSER_LINKS_INTRO, title="Esperando los links", border_style="borde.exito", expand=False))
    links = _poll_for_links(check, timeout, poll_interval)
    if links:
        _print_links_table(links)
    return links


def _poll_for_links(check: Callable[[], list[str]], timeout: float, poll_interval: float) -> list[str] | None:
    """Cuerpo de `wait_for_browser_links`: el bucle de espera con el spinner.

    Args:
        check: Ver `wait_for_browser_links`.
        timeout: Ver `wait_for_browser_links`.
        poll_interval: Ver `wait_for_browser_links`.

    Returns:
        Ver `wait_for_browser_links`.
    """
    deadline = time.monotonic() + timeout
    with console.status("[info]Esperando a que completes la verificación en el navegador...[/info]"):
        while time.monotonic() < deadline:
            links = check()
            if links:
                return links
            line = _wait_for_line(poll_interval)
            if line is not None:
                pasted = [_BRACKETED_PASTE_RE.sub("", raw) for raw in [line, *_drain_buffered_lines()]]
                return _parse_pasted_links(pasted) or None
    console.print("[aviso]No se detectaron los links a tiempo.[/aviso]")
    return None


def _wait_for_line(timeout: float) -> str | None:
    """Espera hasta `timeout` segundos a que el usuario escriba una linea.

    Args:
        timeout: Segundos maximos de espera.

    Returns:
        La linea (con su salto de linea), o None si no llego ninguna. Sin una
        terminal de por medio (ej. en tests) solo espera y devuelve None.
    """
    if not sys.stdin.isatty():
        time.sleep(timeout)
        return None
    ready, _, _ = select.select([sys.stdin], [], [], timeout)
    return sys.stdin.readline() if ready else None


def _drain_buffered_lines() -> list[str]:
    """Lee las lineas que ya estan esperando en stdin, sin bloquear.

    Returns:
        Las lineas que llegaron pegadas junto con la anterior (ver
        `_read_buffered_line`). Corta en un fin de archivo (linea vacia, sin
        salto de linea) para no quedarse leyendo para siempre.
    """
    lines: list[str] = []
    while line := _read_buffered_line():
        lines.append(line)
    return lines


def _print_links_table(urls: list[str]) -> None:
    """Muestra los links detectados con su numero de parte.

    Args:
        urls: Links a mostrar, ya ordenados.
    """
    table = Table(title="Links detectados", border_style="borde.exito", header_style="encabezado.exito")
    table.add_column("Parte", justify="right")
    table.add_column("Link")
    for url in urls:
        part = part_number(url)
        table.add_row(str(part) if part else "-", escape(url))
    console.print(table)


def progress_bar() -> Progress:
    """Crea una barra de progreso de rich para una descarga (o secuencia de partes).

    Returns:
        Un `Progress` listo para usar como context manager.
    """
    return Progress(
        "[progress.description]{task.description}",
        BarColumn(),
        DownloadColumn(),
        TransferSpeedColumn(),
        TimeRemainingColumn(),
        console=console,
    )
