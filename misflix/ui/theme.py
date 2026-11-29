"""Tema de colores de la terminal: la paleta SynthWave '84 del Kitty del usuario.

Toda la presentacion usa estilos por significado (`pregunta`, `aviso`, `error`,
`pista`...) en vez de colores sueltos. Los colores con nombre de Rich ("blue",
"green") se ven con la paleta ANSI de la terminal, que en esta mezcla tonos: "blue"
es el morado oscuro `#614d85`, casi invisible sobre el fondo `#2a2139`, y "green"
es el mismo cian que "cyan". Por eso cada estilo apunta a un color exacto.
"""

from __future__ import annotations

from rich.console import Console
from rich.theme import Theme

# Colores tomados de ~/.config/kitty/kitty.conf (SynthWave '84).
PINK = "#ff7edb"
CYAN = "#36f9f6"
YELLOW = "#fede5d"
RED = "#fe4450"
LAVENDER = "#9d8bca"
GRAY = "#848bbd"
PURPLE = "#614d85"
WHITE = "#ffffff"

THEME = Theme(
    {
        # Estilos de misflix.
        "marca": f"bold {PINK}",
        "borde": PINK,
        "borde.aviso": YELLOW,
        "borde.exito": CYAN,
        "encabezado": f"bold {PINK}",
        "encabezado.exito": f"bold {CYAN}",
        "pregunta": f"bold {CYAN}",
        "info": CYAN,
        "pista": GRAY,
        "secundario": LAVENDER,
        "numero": f"bold {YELLOW}",
        "tamano": CYAN,
        "aviso": YELLOW,
        "error": f"bold {RED}",
        "exito": f"bold {CYAN}",
        "host.mega": RED,
        "host.mediafire": CYAN,
        # Estilos propios de Rich (tablas, reglas, spinner y barras de progreso).
        "table.title": f"bold {CYAN}",
        "rule.line": PINK,
        "status.spinner": PINK,
        "progress.description": WHITE,
        "progress.download": CYAN,
        "progress.data.speed": YELLOW,
        "progress.remaining": LAVENDER,
        "progress.elapsed": LAVENDER,
        "progress.percentage": CYAN,
        "progress.spinner": PINK,
        "bar.back": PURPLE,
        "bar.complete": PINK,
        "bar.finished": CYAN,
        "bar.pulse": PINK,
    }
)

# Sin el resaltado automatico de Rich, que pinta numeros, rutas y urls de cualquier
# mensaje con sus propios colores, fuera de la paleta.
console = Console(theme=THEME, highlight=False)
