from __future__ import annotations

from pathlib import Path

import pytest

from misflix.core.models import Media, MediaKind
from misflix.core.services.download_tracking import DownloadTracker
from misflix.infra.download_store import CANCELLED, COMPLETE, EXTRACTING, FAILED, INTERRUPTED, DownloadStore
from misflix.infra.sql import SqliteDatabase

MEDIA = Media(id="x", title="La Odisea", kind=MediaKind.MOVIE, source="zona-leros", page_url="")


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def store(tmp_path):
    return DownloadStore(SqliteDatabase(tmp_path / "misflix.db"))


def test_a_completed_download_records_its_parts_and_final_path(store):
    clock = FakeClock()
    tracker = DownloadTracker(store, origin="web", clock=clock)
    with tracker.begin(MEDIA, "MEDIAFIRE (UHD 4K)", ["u1", "u2"], Path("/dest")) as job:
        factory = job.wrap_factory(None)
        on_progress = factory(1, 2)
        on_progress(5, 10)
        record = store.get(job.id)
        assert (record.part, record.parts, record.origin) == (1, 2, "web")
        job.extracting()
        assert store.get(job.id).status == EXTRACTING
        job.complete(Path("/dest/La Odisea.mkv"))

    record = store.get(job.id)
    assert record.status == COMPLETE
    assert record.final_path == "/dest/La Odisea.mkv"
    assert record.finished_at is not None


def test_progress_is_written_at_most_once_per_second_except_when_a_part_completes(store):
    clock = FakeClock()
    job = DownloadTracker(store, clock=clock).begin(MEDIA, "", ["u1"], Path("/dest"))
    on_progress = job.wrap_callback(None)

    on_progress(10, 100)
    on_progress(20, 100)
    assert store.get(job.id).bytes_done == 10
    clock.now = 1.5
    on_progress(30, 100)
    assert store.get(job.id).bytes_done == 30
    on_progress(100, 100)
    assert store.get(job.id).bytes_done == 100


def test_the_wrapped_callbacks_still_reach_the_terminal_progress_bar(store):
    seen: list[tuple[int, int]] = []
    job = DownloadTracker(store).begin(MEDIA, "", ["u1"], Path("/dest"))

    job.wrap_callback(lambda done, total: seen.append((done, total)))(1, 2)
    job.wrap_factory(lambda index, total: lambda done, size: seen.append((index, done)))(3, 4)(7, 8)

    assert seen == [(1, 2), (3, 7)]


def test_leaving_the_block_marks_how_it_ended(store):
    tracker = DownloadTracker(store)

    with pytest.raises(KeyboardInterrupt), tracker.begin(MEDIA, "", ["u"], Path("/d")) as interrupted:
        raise KeyboardInterrupt
    with pytest.raises(RuntimeError), tracker.begin(MEDIA, "", ["u"], Path("/d")) as failed:
        raise RuntimeError("se cayo")
    with tracker.begin(MEDIA, "", ["u"], Path("/d")) as left:
        pass

    assert store.get(interrupted.id).status == INTERRUPTED
    assert (store.get(failed.id).status, store.get(failed.id).detail) == (FAILED, "se cayo")
    assert store.get(left.id).status == CANCELLED


def test_giving_up_keeps_the_last_noted_error(store):
    job = DownloadTracker(store).begin(MEDIA, "", ["u"], Path("/d"))

    job.note("el servidor negó el acceso (403)")
    assert store.get(job.id).detail == "el servidor negó el acceso (403)"
    job.gave_up()

    record = store.get(job.id)
    assert (record.status, record.detail) == (FAILED, "el servidor negó el acceso (403)")


class BrokenStore:
    def __init__(self, fail_on_start: bool):
        self.fail_on_start = fail_on_start

    def start(self, **kwargs) -> int:
        if self.fail_on_start:
            raise OSError("la base no responde")
        return 1

    def update(self, download_id: int, **changes) -> None:
        raise OSError("la base no responde")


@pytest.mark.parametrize("fail_on_start", [True, False])
def test_a_broken_database_never_stops_a_download(fail_on_start):
    warnings: list[str] = []
    tracker = DownloadTracker(BrokenStore(fail_on_start), warn=warnings.append)

    with tracker.begin(MEDIA, "", ["u"], Path("/d")) as job:
        job.wrap_callback(None)(1, 2)
        job.wrap_callback(None)(2, 2)
        job.complete(Path("/d/x.mkv"))

    assert len(warnings) == 1


def test_open_without_a_database_or_with_a_broken_one_does_not_register(tmp_path):
    class Unreachable:
        dialect = "sqlite"
        description = "base que no abre"

        def transaction(self):
            raise OSError("no abre")

    warnings: list[str] = []
    assert DownloadTracker.open(None).store is None
    assert DownloadTracker.open(Unreachable(), warn=warnings.append).store is None
    assert "base que no abre" in warnings[0]


def test_begin_records_the_media_card(store):
    media = Media(
        id="dune",
        title="Dune",
        kind=MediaKind.BOOK,
        source="lectulandia",
        page_url="",
        cover_url="https://x/dune.jpg",
        year=1965,
        author="Frank Herbert",
        synopsis="Arrakis.",
    )
    job = DownloadTracker(store).begin(media, "EPUB", ["u"], Path("/d"))

    record = store.get(job.id)
    assert (record.media_id, record.cover_url, record.year, record.author) == (
        "dune",
        "https://x/dune.jpg",
        1965,
        "Frank Herbert",
    )
    assert record.synopsis == "Arrakis."


def test_within_a_series_each_episode_gets_the_series_card(store):
    series = Media(
        id="series:x",
        title="Dark",
        kind=MediaKind.SERIES,
        source="zona-leros",
        page_url="",
        cover_url="https://x/poster.jpg",
        year=2017,
        synopsis="Winden.",
    )
    episode = Media(
        id="episode:x-1x01",
        title="Dark 1x01",
        kind=MediaKind.SERIES,
        source="zona-leros",
        page_url="",
        cover_url="https://x/captura.jpg",
    )
    tracker = DownloadTracker(store, origin="web")

    job = tracker.within(series).begin(episode, "", ["u"], Path("/d"))

    record = store.get(job.id)
    assert (record.title, record.media_id) == ("Dark 1x01", "episode:x-1x01")
    assert (record.cover_url, record.year, record.synopsis) == ("https://x/poster.jpg", 2017, "Winden.")
    assert record.origin == "web"
    assert tracker.begin(episode, "", ["u"], Path("/d")).id is not None
