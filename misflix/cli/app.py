import typer
from typer import rich_utils

from misflix.cli import config, db, download, home, links, search, subs
from misflix.ui.theme import CYAN, GRAY, LAVENDER, PINK, RED, YELLOW

# Typer dibuja la ayuda con su propia consola y sus propios colores, y trae en ingles
# los textos fijos (titulos de los paneles, "[required]", "Aborted."): son constantes
# de modulo que lee al dibujarla, asi que se pasan al tema y al español aca.
rich_utils.STYLE_OPTION = f"bold {CYAN}"
rich_utils.STYLE_SWITCH = f"bold {PINK}"
rich_utils.STYLE_NEGATIVE_OPTION = f"bold {LAVENDER}"
rich_utils.STYLE_NEGATIVE_SWITCH = f"bold {RED}"
rich_utils.STYLE_TYPES = YELLOW
rich_utils.STYLE_USAGE = YELLOW
rich_utils.STYLE_HELPTEXT = GRAY
rich_utils.STYLE_OPTION_DEFAULT = GRAY
rich_utils.STYLE_REQUIRED_SHORT = RED
rich_utils.STYLE_REQUIRED_LONG = RED
rich_utils.STYLE_OPTIONS_PANEL_BORDER = PINK
rich_utils.STYLE_COMMANDS_PANEL_BORDER = PINK
rich_utils.STYLE_COMMANDS_TABLE_FIRST_COLUMN = f"bold {CYAN}"
rich_utils.STYLE_ERRORS_PANEL_BORDER = RED
rich_utils.STYLE_ABORTED = RED
rich_utils.ARGUMENTS_PANEL_TITLE = "Argumentos"
rich_utils.OPTIONS_PANEL_TITLE = "Opciones"
rich_utils.COMMANDS_PANEL_TITLE = "Comandos"
rich_utils.ERRORS_PANEL_TITLE = "Error"
rich_utils.ABORTED_TEXT = "Cancelado."
rich_utils.REQUIRED_LONG_STRING = "[obligatorio]"
rich_utils.DEFAULT_STRING = "[por defecto: {}]"
rich_utils.RICH_HELP = f"Prueba [{PINK}]'{{command_path}} {{help_option}}'[/] para ver la ayuda."

_QUICK = "Uso rápido"
_MORE = "Más comandos"

app = typer.Typer(
    name="misflix",
    help=(
        "Busca y descarga películas, series y libros a tu biblioteca, con portadas en la terminal.\n\n"
        "Sin argumentos abre un menú interactivo, así no hace falta recordar ningún comando."
    ),
    invoke_without_command=True,
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)


@app.callback()
def main(ctx: typer.Context) -> None:
    """Abre el menu interactivo cuando se corre `misflix` sin subcomando.

    Args:
        ctx: Contexto de Typer, para saber si se pidio un subcomando.
    """
    if ctx.invoked_subcommand is None:
        home.run()


@app.command(
    "buscar",
    rich_help_panel=_QUICK,
    help='Busca una película o serie y deja descargarla. Ejemplo: misflix buscar "la odisea"',
)
def buscar(
    texto: str = typer.Argument(help="Qué película o serie buscas."),
    repo: str | None = typer.Option(None, "--repo", help="Buscar solo en este repo."),
) -> None:
    """Atajo en español de `search movies`.

    Args:
        texto: Texto de busqueda.
        repo: Si se da, restringe la busqueda a ese repo.
    """
    search.browse_movies(texto, repo)


@app.command(
    "libro",
    rich_help_panel=_QUICK,
    help='Busca un libro, o con --autor los libros de un autor. Ejemplo: misflix libro --autor "asimov"',
)
def libro(
    texto: str = typer.Argument(help="Qué libro (o autor, con --autor) buscas."),
    autor: bool = typer.Option(False, "--autor", "-a", help="Tomar el texto como un autor."),
    repo: str | None = typer.Option(None, "--repo", help="Buscar solo en este repo."),
) -> None:
    """Atajo en español de `search books`.

    Args:
        texto: Titulo o autor a buscar.
        autor: Si es True, `texto` se trata como un autor.
        repo: Si se da, restringe la busqueda a ese repo.
    """
    search.browse_books(texto, repo, author=autor)


@app.command(
    "pegar",
    rich_help_panel=_QUICK,
    help="Descarga links que ya tienes (de una película, una serie o un libro) y los deja en la biblioteca.",
)
def pegar() -> None:
    """Atajo en español de `links movies`/`links books`, sin tener que elegir subcomando."""
    links.paste()


app.add_typer(subs.app, name="subs", rich_help_panel=_MORE)
app.add_typer(config.app, name="config", rich_help_panel=_MORE)
app.add_typer(db.app, name="db", rich_help_panel=_MORE)
app.add_typer(search.app, name="search", rich_help_panel=_MORE)
app.add_typer(links.app, name="links", rich_help_panel=_MORE)
app.add_typer(download.app, name="download", rich_help_panel=_MORE)
