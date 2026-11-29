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
