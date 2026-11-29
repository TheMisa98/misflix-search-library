"""Pantalla de inicio del menu interactivo: el logo de misflix y Snorlax, en SynthWave '84."""

from __future__ import annotations

from collections.abc import Sequence

from rich.align import Align
from rich.cells import cell_len
from rich.console import Console, Group, RenderableType
from rich.table import Table
from rich.text import Text

from misflix.ui.theme import CYAN, LAVENDER, PINK, YELLOW
from misflix.ui.theme import console as default_console

LOGO = (
    "███╗   ███╗██╗███████╗███████╗██╗     ██╗██╗  ██╗",
    "████╗ ████║██║██╔════╝██╔════╝██║     ██║╚██╗██╔╝",
    "██╔████╔██║██║███████╗█████╗  ██║     ██║ ╚███╔╝ ",
    "██║╚██╔╝██║██║╚════██║██╔══╝  ██║     ██║ ██╔██╗ ",
    "██║ ╚═╝ ██║██║███████║██║     ███████╗██║██╔╝ ██╗",
    "╚═╝     ╚═╝╚═╝╚══════╝╚═╝     ╚══════╝╚═╝╚═╝  ╚═╝",
)

SNORLAX = """\
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣶⣿⣶⣦⣄⣀⣀⣀⣀⣀⣀⣀⣀⣀⣀⣤⣶⣾⣿⣿⣷⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣿⣿⣿⣿⣿⠿⠿⠿⣿⣿⣿⣿⠿⠿⠿⢿⣿⣿⣿⣿⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⠀⢀⡀⣄⠀⠀⠀⠀⠀⠀⠀⣿⣿⠟⠉⠀⢀⣀⠀⠀⠈⠉⠀⠀⣀⣀⠀⠀⠙⢿⣿⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⣀⣶⣿⣿⣿⣾⣇⠀⠀⠀⠀⢀⣿⠃⠀⠀⠀⠀⢀⣀⡀⠀⠀⠀⣀⡀⠀⠀⠀⠀⠀⠹⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⢻⣿⣿⣿⣿⣿⣿⣷⣄⠀⠀⣼⡏⠀⠀⠀⣀⣀⣉⠉⠩⠭⠭⠭⠥⠤⢀⣀⣀⠀⠀⠀⢻⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⣸⣿⣿⣿⣿⣿⣿⣿⣿⣷⣄⣿⠷⠒⠋⠉⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠉⠑⠒⠼⣧⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⢹⣿⣿⣿⣿⣿⣿⣿⣿⡿⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⠳⣦⣀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⡿⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⢿⣷⣦⣀⠀⠀⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠈⣿⣿⣿⣿⣿⡟⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⣿⣿⣷⣄⠀⠀⠀⠀⠀⠀
⠀⠀⠀⠀⢹⣿⣿⣿⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⣿⣿⣿⣿⣷⣄⠀⠀⠀⠀
⠀⠀⠀⠀⠀⣿⣿⣿⣿⡄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⣾⣿⣿⣿⣿⣿⣿⣿⣧⡀⠀⠀
⠀⠀⠀⠀⢠⣿⣿⣿⣿⣿⣶⣤⣄⣠⣤⣤⣶⣶⣾⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⣶⣶⣶⣶⣶⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣷⠀⠀
⠀⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣧⠀
⠀⠀⣀⠀⢸⡿⠿⣿⡿⠋⠉⠛⠻⢿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⠟⠉⠀⠻⠿⠟⠉⢙⣿⣿⣿⣿⣿⣿⡇
⠀⠀⢿⣿⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠙⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡟⠁⠀⠀⠀⠀⠀⠀⠀⠈⠻⠿⢿⡿⣿⠳⠀
⠀⠀⡞⠛⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣇⡀⠀⠀
⢀⣸⣀⡀⠀⠀⠀⠀⣠⣴⣾⣿⣷⣆⠀⢸⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡇⠀⣰⣿⣿⣿⣿⣷⣦⠀⠀⠀⠀⢿⣿⠿⠃⠀
⠘⢿⡿⠃⠀⠀⠀⣸⣿⣿⣿⣿⣿⡿⢀⣾⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡀⢻⣿⣿⣿⣿⣿⣿⠂⠀⠀⠀⡸⠁⠀⠀⠀
⠀⠀⠳⣄⠀⠀⠀⠹⣿⣿⣿⡿⠛⣠⠾⠿⠿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⣿⡿⠿⠿⠿⠳⣄⠙⠛⠿⠿⠛⠉⠀⠀⣀⠜⠁⠀⠀⠀⠀
⠀⠀⠀⠈⠑⠢⠤⠤⠬⠭⠥⠖⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠉⠒⠢⠤⠤⠤⠒⠊⠁⠀⠀⠀⠀⠀⠀"""

SNORLAX_LINES = tuple(SNORLAX.splitlines())

TAGLINE = "películas · series · libros"

# Degradados del banner, todos con colores de la paleta: el logo como un atardecer
# synthwave (amarillo, rosa, lila) y Snorlax en neon (cian, lila, rosa).
_LOGO_STOPS = (YELLOW, PINK, LAVENDER)
_SNORLAX_STOPS = (CYAN, LAVENDER, PINK)
_GAP = 4


def show_banner(console: Console | None = None) -> None:
    """Imprime la pantalla de inicio, acomodada al ancho de la terminal.

    Args:
        console: Consola donde imprimir. Por defecto, la compartida del tema.
    """
    target = console or default_console
    target.print(build_banner(target.size.width))


def build_banner(width: int) -> RenderableType:
    """Arma el banner para `width` columnas.

    Con lugar para los dos, Snorlax va a la izquierda y el logo a su lado,
    centrado en alto; si no entran juntos, uno arriba del otro; y si ni el
    logo entra, solo el nombre en una linea, para no romper el dibujo.

    Args:
        width: Ancho disponible, en columnas.

    Returns:
        Lo que hay que imprimir.
    """
    logo_width = max(cell_len(line) for line in LOGO)
    snorlax_width = max(cell_len(line) for line in SNORLAX_LINES)
    if width < logo_width:
        return Text("misflix", style="marca")

    logo_block = Group(
        gradient_text(LOGO, _LOGO_STOPS),
        Text(""),
        Align.center(Text(TAGLINE, style="pregunta"), width=logo_width),
    )
    snorlax = gradient_text(SNORLAX_LINES, _SNORLAX_STOPS)

    if width >= snorlax_width + _GAP + logo_width:
        grid = Table.grid(padding=(0, _GAP))
        grid.add_column()
        grid.add_column(vertical="middle")
        grid.add_row(snorlax, logo_block)
        return grid
    if width >= snorlax_width:
        return Group(Align.center(logo_block), Text(""), Align.center(snorlax))
    return Align.center(logo_block)


def gradient_text(lines: Sequence[str], stops: Sequence[str]) -> Text:
    """Texto de varias lineas con un degradado vertical entre los colores `stops`.

    Args:
        lines: Lineas a colorear, de arriba a abajo.
        stops: Colores hex (`#rrggbb`) por los que pasa el degradado, en orden.

    Returns:
        Un `Text` que no se parte en lineas nuevas: en una terminal angosta se
        recorta, en vez de deformar el dibujo.
    """
    text = Text(no_wrap=True, overflow="crop")
    for index, line in enumerate(lines):
        position = index / (len(lines) - 1) if len(lines) > 1 else 0.0
        text.append(line, style=f"bold {blend(stops, position)}")
        if index < len(lines) - 1:
            text.append("\n")
    return text


def blend(stops: Sequence[str], position: float) -> str:
    """Color en `position` (0 a 1) de un degradado que pasa por `stops`.

    Args:
        stops: Colores hex (`#rrggbb`), en orden.
        position: Lugar en el degradado: 0 es el primer color y 1 el ultimo.

    Returns:
        El color interpolado, en hex.
    """
    if len(stops) == 1:
        return stops[0]
    scaled = min(max(position, 0.0), 1.0) * (len(stops) - 1)
    index = min(int(scaled), len(stops) - 2)
    fraction = scaled - index
    start, end = _rgb(stops[index]), _rgb(stops[index + 1])
    return "#" + "".join(f"{round(a + (b - a) * fraction):02x}" for a, b in zip(start, end, strict=True))


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)
