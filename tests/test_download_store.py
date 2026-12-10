from __future__ import annotations

import pytest

from misflix.infra.download_store import COMPLETE, DOWNLOADING, EXTRACTING, DownloadStore
from misflix.infra.sql import SqliteDatabase


@pytest.fixture
def store(tmp_path):
    return DownloadStore(SqliteDatabase(tmp_path / "misflix.db"))


def start(store: DownloadStore, title: str = "La Odisea") -> int:
    return store.start(
        kind="movie",
        title=title,
        source="zona-leros",
        option_label="MEDIAFIRE (UHD 4K)",
        urls=["https://www.mediafire.com/file/a/x.part1.rar/file", "https://www.mediafire.com/file/b/x.part2.rar/file"],
        destination="/mnt/misflix/Misflix/Peliculas/The Odyssey (2026)",
        origin="cli",
        pid=1234,
    )


def test_start_registers_a_download_in_progress(store):
    download_id = start(store)

    record = store.get(download_id)
    assert record is not None
    assert record.status == DOWNLOADING and record.active
    assert record.parts == 2 and record.part == 0
    assert record.urls[0].endswith("x.part1.rar/file")
    assert record.pid == 1234 and record.finished_at is None


def test_update_changes_fields_and_rejects_unknown_ones(store):
    download_id = start(store)

    store.update(download_id, part=2, bytes_done=10, bytes_total=100, status=EXTRACTING)
    record = store.get(download_id)
    assert (record.part, record.bytes_done, record.bytes_total, record.status) == (2, 10, 100, EXTRACTING)

    with pytest.raises(ValueError):
        store.update(download_id, title="otro")


def test_recent_active_and_counts(store):
    first = start(store, "Primera")
    second = start(store, "Segunda")
    store.update(first, status=COMPLETE, final_path="/x.mkv", finished_at="2026-11-29T08:00:00+00:00")

    assert [record.id for record in store.recent()] == [second, first]
    assert [record.id for record in store.active()] == [second]
    assert [record.id for record in store.recent(statuses=[COMPLETE])] == [first]
    assert store.counts() == {COMPLETE: 1, DOWNLOADING: 1}
    assert store.get(9999) is None


def test_start_keeps_the_media_card(store):
    download_id = store.start(
        kind="book",
        title="Dune",
        source="lectulandia",
        option_label="EPUB",
        urls=["u"],
        destination="/libros",
        origin="web",
        pid=None,
        media_id="dune",
        cover_url="https://lectulandia.co/dune.jpg",
        year=1965,
        author="Frank Herbert",
        synopsis="Arrakis.",
    )

    record = store.get(download_id)
    assert (record.media_id, record.cover_url, record.year) == ("dune", "https://lectulandia.co/dune.jpg", 1965)
    assert (record.author, record.synopsis) == ("Frank Herbert", "Arrakis.")
    old = store.get(start(store))
    assert (old.media_id, old.cover_url, old.year, old.synopsis) == ("", None, None, None)


def test_a_table_from_before_gets_the_card_columns(tmp_path):
    database = SqliteDatabase(tmp_path / "vieja.db")
    with database.transaction() as conn:
        conn.execute(
            "CREATE TABLE downloads (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, title TEXT NOT NULL,"
            " source TEXT NOT NULL, option_label TEXT NOT NULL DEFAULT '', urls TEXT NOT NULL DEFAULT '[]',"
            " destination TEXT NOT NULL DEFAULT '', final_path TEXT, status TEXT NOT NULL,"
            " detail TEXT NOT NULL DEFAULT '', part INTEGER NOT NULL DEFAULT 0, parts INTEGER NOT NULL DEFAULT 0,"
            " bytes_done INTEGER NOT NULL DEFAULT 0, bytes_total INTEGER NOT NULL DEFAULT 0,"
            " origin TEXT NOT NULL DEFAULT 'cli', pid INTEGER, started_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
            " finished_at TEXT)"
        )
        conn.execute(
            "INSERT INTO downloads (kind, title, source, status, started_at, updated_at)"
            " VALUES ('movie', 'Vieja', 'manual', 'completa', 'x', 'x')"
        )

    store = DownloadStore(database)

    assert [(r.title, r.cover_url, r.media_id) for r in store.recent()] == [("Vieja", None, "")]
