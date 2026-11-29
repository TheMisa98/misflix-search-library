"""Prueba los stores contra un PostgreSQL real.

Se saltea salvo que `MISFLIX_TEST_DATABASE_URL` apunte a una base desechable (se
borran sus tablas de misflix al empezar), por ejemplo:

    MISFLIX_TEST_DATABASE_URL=postgresql://usuario:clave@127.0.0.1:5432/misflix_test uv run pytest
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from misflix.core.services.storage_service import STORE_TABLES, migrate, table_counts
from misflix.infra.download_store import COMPLETE, DownloadStore
from misflix.infra.sql import PostgresDatabase, SqliteDatabase
from misflix.infra.subtitle_store import SubtitleStore, VideoRecord

URL = os.environ.get("MISFLIX_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="sin MISFLIX_TEST_DATABASE_URL")


@pytest.fixture
def database():
    database = PostgresDatabase(URL or "")
    with database.transaction() as conn:
        for table in STORE_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
    yield database
    database.close()


def test_subtitle_store_round_trips_on_postgres(database):
    store = SubtitleStore(database)
    big = VideoRecord(path="/v/a.mkv", size=20_000_000_000, mtime=1700000000.123456, status="ok", score=0.75)
    store.put_video(big)
    store.put_video(VideoRecord(path="/v/a.mkv", size=20_000_000_000, mtime=1700000000.123456, status="corregido"))

    record = store.get_video(Path("/v/a.mkv"))
    assert record.size == 20_000_000_000 and record.mtime == 1700000000.123456 and record.status == "corregido"
    assert store.summary() == {"corregido": 1}
    store.log_action(Path("/v/a.mkv"), "escrito", Path("/v/a.es.srt"), detail="100% verificado")
    assert store.recent_actions()[0].detail == "100% verificado"
    assert store.videos(path_prefix="/v/") and not store.videos(path_prefix="/otra/")


def test_download_store_and_migration_on_postgres(database, tmp_path):
    source = SqliteDatabase(tmp_path / "subs.db")
    SubtitleStore(source).log_action(Path("/v/a.mkv"), "escrito")
    DownloadStore(source).start("movie", "Vieja", "manual", "", ["u"], "/d", "cli", None)

    migrate(source, database)
    assert table_counts(database)["actions"] == 1

    downloads = DownloadStore(database)
    new_id = downloads.start("movie", "Nueva", "zona-leros", "MEDIAFIRE", ["u1", "u2"], "/d", "web", 1)
    assert new_id == 2  # el contador siguio despues de los ids migrados
    downloads.update(new_id, status=COMPLETE, final_path="/d/x.mkv")
    assert downloads.get(new_id).status == COMPLETE
    SubtitleStore(database).log_action(Path("/v/b.mkv"), "escrito")
    assert len(SubtitleStore(database).recent_actions()) == 2
