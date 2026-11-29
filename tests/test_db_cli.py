from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import typer

from misflix.cli import db
from misflix.config.settings import Settings
from misflix.infra.sql import SqliteDatabase
from misflix.infra.subtitle_store import SubtitleStore, VideoRecord


def settings_for(tmp_path: Path, database_url: str | None = None) -> Settings:
    return Settings(
        movies_dir=tmp_path,
        books_dir=tmp_path,
        series_dir=tmp_path,
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
        database_url=database_url,
    )


def test_settings_never_show_the_database_password(tmp_path):
    settings = settings_for(tmp_path, "postgresql://mramos:s3cr3t@127.0.0.1:5432/misflix")

    assert "s3cr3t" not in repr(settings)
    assert replace(settings).database_url.endswith("/misflix")


def test_estado_lists_the_tables_of_the_configured_database(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(db, "get_settings", lambda: settings_for(tmp_path))
    SubtitleStore(SqliteDatabase(tmp_path / "state" / "subs.db"))

    db.estado()

    out = capsys.readouterr().out
    assert "SQLite" in out and "videos" in out and "MISFLIX_DATABASE_URL" in out


def test_migrar_needs_a_postgres_url(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(db, "get_settings", lambda: settings_for(tmp_path))

    with pytest.raises(typer.Exit):
        db.migrar(desde=None, reemplazar=False)
    assert "No hay una base PostgreSQL configurada" in capsys.readouterr().out


def test_migrar_copies_into_the_configured_database(monkeypatch, tmp_path, capsys):
    source = tmp_path / "origen.db"
    SubtitleStore(SqliteDatabase(source)).put_video(VideoRecord(path="/v/a.mkv", size=1, mtime=1.0, status="ok"))
    target = SqliteDatabase(tmp_path / "destino.db")
    monkeypatch.setattr(db, "get_settings", lambda: settings_for(tmp_path, "postgresql://x:y@127.0.0.1/misflix"))
    monkeypatch.setattr(db, "open_database", lambda url, state_dir: target)

    db.migrar(desde=source, reemplazar=False)

    assert SubtitleStore(target).get_video(Path("/v/a.mkv")).status == "ok"
    assert "filas copiadas" in capsys.readouterr().out
    with pytest.raises(typer.Exit):
        db.migrar(desde=source, reemplazar=False)
