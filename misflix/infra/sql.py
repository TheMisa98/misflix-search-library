"""Base de datos de misflix: SQLite (local, para tests o sin configurar) o PostgreSQL.

Los stores (`subtitle_store.py`, `download_store.py`) escriben el SQL una sola vez,
con placeholders `?` y sin depender del motor; lo que cambia entre SQLite y
PostgreSQL vive aca:

- placeholders (`?` en SQLite, `%s` en psycopg),
- tipos del esquema (`{id}`, `{real}`, `{bigint}` en el DDL),
- "insertar o reemplazar" (`INSERT OR REPLACE` vs `ON CONFLICT ... DO UPDATE`),
- columnas agregadas despues de crear una tabla,
- la conexion: SQLite abre una por operacion (como siempre); PostgreSQL mantiene
  una sola, protegida con un lock, y se reconecta si el servidor se reinicio.

Cual se usa lo decide `open_database`: con `MISFLIX_DATABASE_URL` configurada,
PostgreSQL; sin ella, el SQLite de siempre bajo la carpeta de estado.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import psycopg

from misflix.core.ports import Connection, Cursor, Database, Dialect, SqlParams

__all__ = ["Connection", "Cursor", "Database", "Dialect", "SqlParams"]

_TYPES: dict[Dialect, dict[str, str]] = {
    "sqlite": {"id": "INTEGER PRIMARY KEY AUTOINCREMENT", "real": "REAL", "bigint": "INTEGER"},
    "postgres": {"id": "BIGSERIAL PRIMARY KEY", "real": "DOUBLE PRECISION", "bigint": "BIGINT"},
}


class SqliteDatabase:
    """Archivo SQLite: una conexion por operacion, en modo WAL.

    Attributes:
        path: Archivo de la base.
        dialect: Siempre "sqlite".
        description: La ruta del archivo.
    """

    dialect: Dialect = "sqlite"

    def __init__(self, path: Path):
        """Abre (o crea) la base en `path`.

        Args:
            path: Archivo SQLite; su carpeta se crea si no existe.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.description = str(path)

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """Una conexion dentro de una transaccion (commit al salir sin error).

        Yields:
            La conexion.
        """
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            with conn:
                yield conn
        finally:
            conn.close()


class _PostgresConnection:
    """Adapta una conexion de psycopg al `execute` con `?` que usan los stores."""

    def __init__(self, conn: psycopg.Connection[tuple[object, ...]]):
        self._conn = conn

    def execute(self, sql: str, params: SqlParams = ()) -> Cursor:
        return self._conn.execute(_to_psycopg(sql), list(params))


class PostgresDatabase:
    """Base PostgreSQL: una conexion persistente, compartida entre hilos con un lock.

    Attributes:
        url: Url de conexion (`postgresql://usuario:clave@host:puerto/base`).
        dialect: Siempre "postgres".
        description: La url sin la contraseña.
    """

    dialect: Dialect = "postgres"

    def __init__(self, url: str, connect_timeout: int = 10):
        """Prepara la conexion; se abre recien al primer uso.

        Args:
            url: Url de conexion.
            connect_timeout: Segundos para conectar antes de rendirse.
        """
        self.url = url
        self.description = mask_url(url)
        self._connect_timeout = connect_timeout
        self._conn: psycopg.Connection[tuple[object, ...]] | None = None
        self._lock = threading.RLock()

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """Una transaccion sobre la conexion compartida (commit al salir sin error).

        Si la conexion se cayo (el contenedor se reinicio, por ejemplo), se
        reabre una vez antes de empezar.

        Yields:
            La conexion.
        """
        with self._lock:
            conn = self._connection()
            with conn.transaction():
                yield _PostgresConnection(conn)

    def close(self) -> None:
        """Cierra la conexion compartida, si estaba abierta."""
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _connection(self) -> psycopg.Connection[tuple[object, ...]]:
        if self._conn is not None and not self._conn.closed and not self._conn.broken:
            return self._conn
        self._conn = psycopg.connect(self.url, autocommit=True, connect_timeout=self._connect_timeout)
        return self._conn


def open_database(database_url: str | None, state_dir: Path) -> Database:
    """La base configurada: PostgreSQL si hay url, si no el SQLite de siempre.

    Args:
        database_url: `MISFLIX_DATABASE_URL`, o None.
        state_dir: Carpeta de estado, donde vive el SQLite (`subs.db`, nombre
            que se mantiene para no perder la base existente).

    Returns:
        La base.
    """
    if database_url:
        return PostgresDatabase(database_url)
    return SqliteDatabase(state_dir / "subs.db")


def create_schema(database: Database, ddl: str, added_columns: Sequence[tuple[str, str, str]] = ()) -> None:
    """Crea las tablas de `ddl` y las columnas agregadas despues, si faltan.

    Args:
        database: Base donde crearlas.
        ddl: Sentencias `CREATE ... IF NOT EXISTS` separadas por `;`, con los
            tipos `{id}`, `{real}` y `{bigint}` sin resolver.
        added_columns: `(tabla, columna, definicion)` que las bases creadas
            con una version anterior del esquema pueden no tener.
    """
    statements = [s.strip() for s in ddl.format(**_TYPES[database.dialect]).split(";") if s.strip()]
    with database.transaction() as conn:
        for statement in statements:
            conn.execute(statement)
        for table, column, definition in added_columns:
            if database.dialect == "postgres":
                conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition}")
            elif column not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def upsert_sql(database: Database, table: str, columns: Sequence[str], keys: Sequence[str]) -> str:
    """`INSERT` que reemplaza la fila si ya existe una con las mismas `keys`.

    Args:
        database: Base para la que armarlo.
        table: Tabla.
        columns: Columnas a insertar, en el orden de los parametros.
        keys: Columnas de la clave primaria (o unica).

    Returns:
        El SQL, con placeholders `?`.
    """
    names = ", ".join(columns)
    marks = ", ".join("?" * len(columns))
    if database.dialect == "sqlite":
        return f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({marks})"
    updates = ", ".join(f"{column} = EXCLUDED.{column}" for column in columns if column not in keys)
    conflict = f"DO UPDATE SET {updates}" if updates else "DO NOTHING"
    return f"INSERT INTO {table} ({names}) VALUES ({marks}) ON CONFLICT ({', '.join(keys)}) {conflict}"


def mask_url(url: str) -> str:
    """`url` sin la contraseña, para mostrarla o loguearla.

    Args:
        url: Url de conexion.

    Returns:
        La url con la contraseña reemplazada por `***`.
    """
    scheme, sep, rest = url.partition("://")
    if not sep or "@" not in rest:
        return url
    credentials, _, host = rest.rpartition("@")
    user = credentials.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}"


class MigrationError(RuntimeError):
    """No se pudo copiar una tabla (por ejemplo, el destino ya tiene datos)."""


def table_exists(database: Database, table: str) -> bool:
    """Indica si `table` existe en `database`.

    Args:
        database: Base.
        table: Nombre de la tabla.

    Returns:
        True si existe.
    """
    with database.transaction() as conn:
        if database.dialect == "sqlite":
            row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = ?",
                (table,),
            ).fetchone()
    return row is not None


def table_columns(database: Database, table: str) -> list[str]:
    """Columnas de `table`, en orden.

    Args:
        database: Base.
        table: Nombre de la tabla.

    Returns:
        Los nombres de las columnas.
    """
    with database.transaction() as conn:
        if database.dialect == "sqlite":
            return [as_text(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")]
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = current_schema() AND table_name = ? ORDER BY ordinal_position",
            (table,),
        )
        return [as_text(row[0]) for row in rows]


def count_rows(database: Database, table: str) -> int:
    """Cantidad de filas de `table`.

    Args:
        database: Base.
        table: Nombre de la tabla.

    Returns:
        La cantidad.
    """
    with database.transaction() as conn:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return as_int(row[0]) if row else 0


def copy_table(source: Database, target: Database, table: str, replace: bool = False) -> int:
    """Copia todas las filas de `table` de `source` a `target` (que ya tiene que tener la tabla).

    Se copian las columnas que existen en las dos. En PostgreSQL, si la tabla
    tiene una columna `id` autoincremental, su contador se ajusta al mayor id
    copiado, para que las filas nuevas no choquen con las viejas.

    Args:
        source: Base de origen.
        target: Base de destino.
        table: Tabla a copiar.
        replace: Si es True, borra lo que ya hubiera en el destino antes de
            copiar; si es False y el destino tiene filas, no copia nada.

    Returns:
        Cantidad de filas copiadas.

    Raises:
        MigrationError: Si el destino ya tiene filas y `replace` es False.
    """
    target_columns = set(table_columns(target, table))
    columns = [column for column in table_columns(source, table) if column in target_columns]
    names = ", ".join(columns)
    with source.transaction() as conn:
        rows = conn.execute(f"SELECT {names} FROM {table}").fetchall()

    with target.transaction() as conn:
        existing = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        if existing and as_int(existing[0]) and not replace:
            raise MigrationError(f"{table} ya tiene {existing[0]} filas en el destino")
        if replace:
            conn.execute(f"DELETE FROM {table}")
        insert = f"INSERT INTO {table} ({names}) VALUES ({', '.join('?' * len(columns))})"
        for row in rows:
            conn.execute(insert, row)
        if target.dialect == "postgres" and "id" in columns:
            conn.execute(
                f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE(MAX(id), 0) + 1, false) FROM {table}"
            )
    return len(rows)


def as_text(value: object) -> str:
    """Un valor leido de la base que tiene que ser texto.

    Args:
        value: Valor de una fila.

    Returns:
        El texto.

    Raises:
        TypeError: Si no es texto (la fila no es la esperada).
    """
    if not isinstance(value, str):
        raise TypeError(f"se esperaba texto en la base, llego {value!r}")
    return value


def as_optional_text(value: object) -> str | None:
    """Como `as_text`, pero acepta NULL.

    Args:
        value: Valor de una fila.

    Returns:
        El texto, o None.
    """
    return None if value is None else as_text(value)


def as_int(value: object) -> int:
    """Un valor leido de la base que tiene que ser un entero.

    Args:
        value: Valor de una fila.

    Returns:
        El entero.

    Raises:
        TypeError: Si no es un entero.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"se esperaba un entero en la base, llego {value!r}")
    return value


def as_float(value: object) -> float:
    """Un valor leido de la base que tiene que ser un numero.

    Args:
        value: Valor de una fila.

    Returns:
        El numero, como float.

    Raises:
        TypeError: Si no es un numero.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise TypeError(f"se esperaba un numero en la base, llego {value!r}")
    return float(value)


def _to_psycopg(sql: str) -> str:
    """Pasa los placeholders `?` al `%s` de psycopg (y escapa los `%` literales).

    Args:
        sql: SQL con placeholders `?`. Los stores no usan `?` literales.

    Returns:
        El SQL para psycopg.
    """
    return sql.replace("%", "%%").replace("?", "%s")
