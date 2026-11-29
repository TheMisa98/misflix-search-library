from pathlib import Path

import typer
from rich.markup import escape
from rich.table import Table

from misflix.config.settings import get_settings, user_config_file
from misflix.core.services.download_service import open_database
from misflix.ui import prompts

app = typer.Typer(help="Ver la configuración: carpetas de descarga y archivos de configuración.")


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    """`misflix config` solo ya muestra la configuracion, sin tener que escribir `show`.

    Args:
        ctx: Contexto de Typer, para saber si se pidio un subcomando.
    """
    if ctx.invoked_subcommand is None:
        show()


@app.command("show", help="Muestra las carpetas donde se guarda cada cosa y de qué archivos se leyeron.")
def show() -> None:
    """Muestra la configuracion actual en una tabla legible.

    Antes imprimia el `Settings(...)` crudo de Python. Ahora cada carpeta va
    en su fila, con la variable que la define y si existe en disco (una
    carpeta de la biblioteca que no existe es la causa tipica de "no encontre
    nada"), y al final los `.env` que se leyeron.
    """
    settings = get_settings()
    table = Table(title="Configuración de misflix", border_style="borde", header_style="encabezado")
    table.add_column("Qué")
    table.add_column("Carpeta")
    table.add_column("Variable", style="pista")
    table.add_column("¿Existe?", justify="center")

    rows: list[tuple[str, Path, str]] = [
        ("Películas", settings.movies_dir, "MISFLIX_MOVIES_DIR"),
        ("Series", settings.series_dir, "MISFLIX_SERIES_DIR"),
        ("Libros", settings.books_dir, "MISFLIX_BOOKS_DIR"),
        ("Estado (subtítulos)", settings.state_dir, ""),
        ("Caché", settings.cache_dir, ""),
    ]
    for label, path, variable in rows:
        exists = "[exito]sí[/exito]" if path.is_dir() else "[error]no[/error]"
        table.add_row(label, str(path), variable, exists)
    prompts.console.print(table)

    database = open_database(settings.database_url, settings.state_dir)
    engine = "PostgreSQL" if database.dialect == "postgres" else "SQLite"
    prompts.console.print(f"[pista]Base de datos:[/pista] {engine} · {escape(database.description)}")

    if settings.config_files:
        read = ", ".join(str(path) for path in settings.config_files)
        prompts.console.print(f"[pista]Leída de: {read}[/pista]")
    else:
        prompts.console.print(
            "[aviso]No se leyó ningún archivo de configuración: se usan las carpetas por defecto.[/aviso]\n"
            f"[pista]Para cambiarlas, crea {user_config_file()} (ver .env.example en el repo).[/pista]"
        )
