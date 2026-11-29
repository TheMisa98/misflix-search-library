"""Menu interactivo: lo que abre `misflix` sin argumentos."""

from collections.abc import Callable

from misflix.cli import config, links, search, subs
from misflix.ui import banner, prompts

_HINT = "[pista]Elige con el número · Enter sale · misflix -h para ver los comandos directos[/pista]"


def run() -> None:
    """Muestra el menu principal y repite hasta que el usuario elige salir.

    Arranca con el banner (el logo de misflix y Snorlax, ver
    `ui/banner.py`). Cada opcion corre el mismo flujo que su comando
    (`buscar`, `libro`, `pegar`, `subs status`, `config show`), asi que no
    hace falta recordar ninguno para usar misflix. Ctrl+C durante una opcion
    vuelve al menu en vez de cortar todo; en el menu mismo, sale.
    """
    banner.show_banner(prompts.console)
    prompts.console.print(_HINT)
    labels = [label for label, _ in _ACTIONS]
    while True:
        try:
            choice = prompts.choose_from_list("¿Qué quieres hacer?", labels, back_label="salir")
        except KeyboardInterrupt, EOFError:
            choice = None
        if choice is None:
            prompts.console.print("[pista]Hasta luego.[/pista]")
            return

        _, action = _ACTIONS[choice]
        try:
            action()
        except KeyboardInterrupt:
            prompts.console.print("\n[aviso]Cancelado. De vuelta al menú.[/aviso]")


def _search_movies() -> None:
    query = prompts.ask_text("¿Qué película o serie buscas?")
    if query:
        search.browse_movies(query)


def _search_books() -> None:
    query = prompts.ask_text("¿Qué libro buscas?")
    if query:
        search.browse_books(query)


def _search_author() -> None:
    query = prompts.ask_text("¿De qué autor?")
    if query:
        search.browse_books(query, author=True)


def _subtitles_status() -> None:
    subs.status(path=None, all_rows=False, actions=10)


_ACTIONS: list[tuple[str, Callable[[], None]]] = [
    ("Buscar una película o serie", _search_movies),
    ("Buscar un libro", _search_books),
    ("Ver los libros de un autor", _search_author),
    ("Descargar links que ya tengo", links.paste),
    ("Ver el estado de los subtítulos", _subtitles_status),
    ("Ver la configuración", config.show),
]
