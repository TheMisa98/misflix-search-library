"""La base de datos de misflix como un todo: que tablas hay y como pasar los datos de un motor a otro."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from misflix.core.ports import Database
from misflix.infra.download_store import DownloadStore
from misflix.infra.sql import MigrationError, SqliteDatabase, copy_table, count_rows, table_exists
from misflix.infra.sql import open_database as open_database
from misflix.infra.subtitle_store import SubtitleStore

__all__ = ["MigrationError", "STORE_TABLES", "migrate", "open_database", "prepare", "sqlite_database", "table_counts"]

# Todas las tablas de misflix, en un orden que respeta que dependen unas de otras (ninguna, hoy).
STORE_TABLES = ("videos", "detections", "probes", "attempts", "searches", "actions", "downloads")


def sqlite_database(path: Path) -> Database:
    """Un archivo SQLite como base de misflix (por ejemplo, el origen de una migracion).

    Args:
        path: Archivo SQLite.

    Returns:
        La base.
    """
    return SqliteDatabase(path)


def prepare(database: Database) -> None:
    """Crea en `database` todas las tablas de misflix que falten.

    Args:
        database: Base a preparar.
    """
    SubtitleStore(database)
    DownloadStore(database)


def table_counts(database: Database) -> dict[str, int]:
    """Cantidad de filas de cada tabla de misflix que exista en `database`.

    Args:
        database: Base a revisar.

    Returns:
        Tabla -> cantidad de filas (las que no existen no aparecen).
    """
    return {table: count_rows(database, table) for table in STORE_TABLES if table_exists(database, table)}


def migrate(
    source: Database,
    target: Database,
    replace: bool = False,
    on_table: Callable[[str, int], None] = lambda _table, _rows: None,
) -> dict[str, int]:
    """Copia todos los datos de misflix de `source` a `target`.

    Primero crea las tablas en el destino y revisa que esten vacias (salvo
    con `replace`), asi una migracion a medias no mezcla datos viejos y nuevos.
    Las tablas que el origen no tiene (por ejemplo, `downloads` en una base de
    antes del registro de descargas) se saltean.

    Args:
        source: Base de origen (el SQLite de siempre).
        target: Base de destino (PostgreSQL).
        replace: Si es True, reemplaza lo que ya hubiera en el destino.
        on_table: Se llama con cada tabla copiada y su cantidad de filas.

    Returns:
        Tabla -> filas copiadas.

    Raises:
        MigrationError: Si el destino ya tiene datos y `replace` es False.
    """
    prepare(target)
    tables = [table for table in STORE_TABLES if table_exists(source, table)]
    if not replace:
        busy = {table: rows for table in tables if (rows := count_rows(target, table))}
        if busy:
            detail = ", ".join(f"{table} ({rows})" for table, rows in busy.items())
            raise MigrationError(f"el destino ya tiene datos: {detail}")

    copied: dict[str, int] = {}
    for table in tables:
        copied[table] = copy_table(source, target, table, replace=replace)
        on_table(table, copied[table])
    return copied
