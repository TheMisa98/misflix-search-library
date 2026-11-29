from __future__ import annotations

from pathlib import Path

import pytest

from misflix.core.services.storage_service import MigrationError, migrate, table_counts
from misflix.infra.download_store import DownloadStore
from misflix.infra.sql import SqliteDatabase
from misflix.infra.subtitle_store import SubtitleStore, VideoRecord


def filled_source(tmp_path: Path) -> SqliteDatabase:
    database = SqliteDatabase(tmp_path / "subs.db")
    store = SubtitleStore(database)
    store.put_video(VideoRecord(path="/v/a.mkv", size=20_000_000_000, mtime=1.5, status="ok"))
    store.put_video(VideoRecord(path="/v/b.mkv", size=1, mtime=2.25, status="dudoso", score=0.3))
    store.log_action(Path("/v/a.mkv"), "escrito", Path("/v/a.es.srt"), detail="bajado")
    store.add_attempt(Path("/v/a.mkv"), "subdivx", "123", "ok", 0.9, verifier=3)
    return database


def test_migrate_copies_every_table_and_keeps_the_values(tmp_path):
    source = filled_source(tmp_path)
    target = SqliteDatabase(tmp_path / "destino.db")
    seen: list[str] = []

    copied = migrate(source, target, on_table=lambda table, rows: seen.append(table))

    assert copied["videos"] == 2 and copied["actions"] == 1 and copied["attempts"] == 1
    assert "downloads" not in copied  # el origen es de antes del registro de descargas
    assert seen == list(copied)
    migrated = SubtitleStore(target)
    assert migrated.get_video(Path("/v/a.mkv")).size == 20_000_000_000
    assert migrated.get_video(Path("/v/b.mkv")).score == 0.3
    assert migrated.recent_actions()[0].detail == "bajado"
    assert migrated.was_tried(Path("/v/a.mkv"), "subdivx", "123", verifier=3)


def test_migrate_refuses_a_target_with_data_unless_replacing(tmp_path):
    source = filled_source(tmp_path)
    target = SqliteDatabase(tmp_path / "destino.db")
    migrate(source, target)

    with pytest.raises(MigrationError, match="videos"):
        migrate(source, target)
    assert migrate(source, target, replace=True)["videos"] == 2


def test_table_counts_lists_only_existing_tables(tmp_path):
    database = SqliteDatabase(tmp_path / "x.db")
    DownloadStore(database)

    assert table_counts(database) == {"downloads": 0}
