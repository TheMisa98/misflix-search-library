from __future__ import annotations

import pytest

from misflix.infra.sql import (
    MigrationError,
    PostgresDatabase,
    SqliteDatabase,
    as_float,
    as_int,
    as_optional_text,
    as_text,
    copy_table,
    count_rows,
    create_schema,
    mask_url,
    open_database,
    table_columns,
    table_exists,
    upsert_sql,
)

URL = "postgresql://mramos:s3cr3t@127.0.0.1:5432/misflix"


def test_open_database_picks_postgres_only_when_there_is_a_url(tmp_path):
    assert isinstance(open_database(None, tmp_path), SqliteDatabase)
    assert open_database(None, tmp_path).description == str(tmp_path / "subs.db")
    database = open_database(URL, tmp_path)
    assert isinstance(database, PostgresDatabase)
    assert "s3cr3t" not in database.description


def test_mask_url_hides_only_the_password():
    assert mask_url(URL) == "postgresql://mramos:***@127.0.0.1:5432/misflix"
    assert mask_url("postgresql://localhost/misflix") == "postgresql://localhost/misflix"
    assert mask_url("/ruta/a/subs.db") == "/ruta/a/subs.db"


def test_upsert_sql_per_dialect(tmp_path):
    sqlite = SqliteDatabase(tmp_path / "a.db")
    postgres = PostgresDatabase(URL)

    assert upsert_sql(sqlite, "t", ("k", "v"), ("k",)) == "INSERT OR REPLACE INTO t (k, v) VALUES (?, ?)"
    assert upsert_sql(postgres, "t", ("k", "v"), ("k",)) == (
        "INSERT INTO t (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v"
    )
    assert upsert_sql(postgres, "t", ("k",), ("k",)).endswith("ON CONFLICT (k) DO NOTHING")


def test_create_schema_resolves_types_and_adds_missing_columns(tmp_path):
    database = SqliteDatabase(tmp_path / "a.db")
    create_schema(database, "CREATE TABLE IF NOT EXISTS t (id {id}, n {bigint}, x {real})")
    create_schema(database, "CREATE TABLE IF NOT EXISTS t (id {id})", [("t", "extra", "TEXT NOT NULL DEFAULT ''")])
    create_schema(database, "CREATE TABLE IF NOT EXISTS t (id {id})", [("t", "extra", "TEXT NOT NULL DEFAULT ''")])

    assert table_exists(database, "t")
    assert not table_exists(database, "otra")
    assert table_columns(database, "t") == ["id", "n", "x", "extra"]


def test_copy_table_refuses_a_non_empty_target_unless_replacing(tmp_path):
    source = SqliteDatabase(tmp_path / "origen.db")
    target = SqliteDatabase(tmp_path / "destino.db")
    for database in (source, target):
        create_schema(database, "CREATE TABLE IF NOT EXISTS t (id {id}, nombre TEXT)")
    with source.transaction() as conn:
        conn.execute("INSERT INTO t (nombre) VALUES (?)", ("uno",))
        conn.execute("INSERT INTO t (nombre) VALUES (?)", ("dos",))

    assert copy_table(source, target, "t") == 2
    assert count_rows(target, "t") == 2
    with pytest.raises(MigrationError):
        copy_table(source, target, "t")
    assert copy_table(source, target, "t", replace=True) == 2
    assert count_rows(target, "t") == 2


def test_row_converters_check_types():
    assert as_text("a") == "a"
    assert as_optional_text(None) is None
    assert as_int(3) == 3
    assert as_float(2) == 2.0
    for converter, value in ((as_text, 1), (as_int, "1"), (as_int, True), (as_float, "x")):
        with pytest.raises(TypeError):
            converter(value)
