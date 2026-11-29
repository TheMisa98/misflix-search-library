"""Comandos `misflix db ...`: ver la base de datos y pasar los datos de SQLite a PostgreSQL."""

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from rich.table import Table

from misflix.config.settings import get_settings, user_config_file
from misflix.core.services.storage_service import (
    MigrationError,
    migrate,
    open_database,
    sqlite_database,
    table_counts,
)
from misflix.ui import prompts

app = typer.Typer(help="Base de datos de misflix: ver qué guarda y pasar los datos de SQLite a PostgreSQL.")


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    """`misflix db` solo muestra el estado, igual que `misflix db estado`.

    Args:
        ctx: Contexto de Typer, para saber si se pidio un subcomando.
    """
    if ctx.invoked_subcommand is None:
        estado()


@app.command("estado", help="Muestra qué base se usa (PostgreSQL o SQLite) y cuántas filas tiene cada tabla.")
def estado() -> None:
    """Muestra la base configurada y sus tablas."""
    settings = get_settings()
    database = open_database(settings.database_url, settings.state_dir)
    engine = "PostgreSQL" if database.dialect == "postgres" else "SQLite"
    prompts.console.print(f"[pregunta]{engine}[/pregunta] · {escape(database.description)}")
    try:
        counts = table_counts(database)
    except Exception as exc:
        prompts.console.print(f"[error]No se pudo leer la base: {escape(str(exc))}[/error]")
        raise typer.Exit(1) from exc

    table = Table(border_style="borde", header_style="encabezado")
    table.add_column("Tabla")
    table.add_column("Filas", justify="right", style="numero")
    for name, rows in counts.items():
        table.add_row(name, str(rows))
    prompts.console.print(table)
    if database.dialect == "sqlite":
        prompts.console.print(
            f"[pista]Para usar PostgreSQL, define MISFLIX_DATABASE_URL en {user_config_file()} "
            "y corre `misflix db migrar`.[/pista]"
        )


@app.command("migrar", help="Copia todo lo guardado en el SQLite de siempre a la base PostgreSQL configurada.")
def migrar(
    desde: Annotated[
        Path | None, typer.Option("--desde", help="SQLite de origen (por defecto, el de siempre).")
    ] = None,
    reemplazar: bool = typer.Option(False, "--reemplazar", help="Borrar lo que ya haya en PostgreSQL antes."),
) -> None:
    """Pasa los datos de SQLite a PostgreSQL.

    Args:
        desde: SQLite de origen; por defecto `~/.local/state/misflix/subs.db`.
        reemplazar: Si es True, reemplaza lo que ya hubiera en el destino.
    """
    settings = get_settings()
    if not settings.database_url:
        prompts.console.print(
            f"[error]No hay una base PostgreSQL configurada.[/error] Define MISFLIX_DATABASE_URL en "
            f"{user_config_file()} (por ejemplo postgresql://usuario:clave@127.0.0.1:5432/misflix)."
        )
        raise typer.Exit(1)

    source_path = desde or settings.state_dir / "subs.db"
    if not source_path.exists():
        prompts.console.print(f"[error]No existe {escape(str(source_path))}.[/error]")
        raise typer.Exit(1)

    source = sqlite_database(source_path)
    target = open_database(settings.database_url, settings.state_dir)
    prompts.console.print(f"[pista]De {escape(source.description)} a {escape(target.description)}[/pista]")
    try:
        copied = migrate(
            source,
            target,
            replace=reemplazar,
            on_table=lambda name, rows: prompts.console.print(f"  {name}: [numero]{rows}[/numero] filas"),
        )
    except MigrationError as exc:
        prompts.console.print(
            f"[error]No se migró nada: {escape(str(exc))}.[/error]\n"
            "[pista]Si quieres pisar lo que hay, vuelve a correrlo con --reemplazar.[/pista]"
        )
        raise typer.Exit(1) from exc
    prompts.console.print(f"[exito]✔ Listo:[/exito] {sum(copied.values())} filas copiadas.")
