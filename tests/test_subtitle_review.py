from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from misflix.core.services.subtitle_service import ReviewError, SubtitleReview, SubtitleStatus
from misflix.infra.process_lock import exclusive_lock
from misflix.infra.subtitle_store import SubtitleStore, VideoRecord


@pytest.fixture
def setup(tmp_path):
    library = tmp_path / "lib"
    library.mkdir()
    video = library / "Peli (2020).mkv"
    video.write_bytes(b"video")
    store = SubtitleStore(tmp_path / "subs.db")
    store.put_video(VideoRecord(path=str(video), size=5, mtime=1.0, status="dudoso", detail="puntaje bajo"))
    store.add_attempt(video, "subdivx", "123", "dudoso", 0.41, 3)
    review = SubtitleReview(store, tmp_path / "respaldo", tmp_path / "subs.lock")
    return review, store, video


def uncertain(video: Path) -> Path:
    path = video.with_name(f"{video.stem}.es.dudoso.srt")
    path.write_text("1\n00:00:01,000 --> 00:00:02,000\nHola\n")
    return path


def test_review_shows_attempts_files_and_what_can_be_done(setup):
    review, _, video = setup
    uncertain(video)

    detail = review.review(video)

    assert detail.record.status == "dudoso" and detail.can_retry
    assert [(a.source, a.candidate_id, a.score) for a in detail.attempts] == [("subdivx", "123", 0.41)]
    assert detail.uncertain_file is not None and detail.subtitle_file is None


def test_accept_turns_the_uncertain_into_the_regular_subtitle(setup):
    review, store, video = setup
    uncertain(video)
    old = video.with_name(f"{video.stem}.es.srt")
    old.write_text("viejo")

    review.accept(video)

    record = store.get_video(video)
    assert old.read_text().endswith("Hola\n") and not video.with_name(f"{video.stem}.es.dudoso.srt").exists()
    assert record.status == SubtitleStatus.IN_SYNC and record.detail == "dudoso aceptado a mano"
    assert record.sidecars  # firma nueva: la proxima pasada no lo reevalua
    assert [a.action for a in store.actions(video)] == ["aceptado", "respaldado"]
    assert Path(store.backups(video)[0].backup).read_text() == "viejo"


def test_reject_moves_it_to_the_backup_and_waits_before_searching_again(setup):
    review, store, video = setup
    path = uncertain(video)

    review.reject(video)

    record = store.get_video(video)
    assert not path.exists() and Path(store.backups(video)[0].backup).exists()
    assert record.status == SubtitleStatus.NOT_FOUND and record.subtitle_path is None
    assert datetime.fromisoformat(record.retry_after) > datetime.now(UTC)


def test_retry_clears_the_waiting_period_but_not_for_solved_videos(setup):
    review, store, video = setup
    store.put_video(VideoRecord(path=str(video), size=5, mtime=1.0, status="no_encontrado", retry_after="2999-01-01"))

    review.retry(video)

    assert store.get_video(video).retry_after is None
    store.put_video(VideoRecord(path=str(video), size=5, mtime=1.0, status="ok"))
    with pytest.raises(ReviewError, match="ya tiene"):
        review.retry(video)


def test_restore_brings_back_a_backup_without_overwriting(setup):
    review, store, video = setup
    path = uncertain(video)
    review.reject(video)
    backup = store.backups(video)[0].backup
    assert review.review(video).restorable[0].backup == backup

    review.restore(video, backup)

    assert path.exists() and Path(backup).exists()
    assert review.review(video).restorable == []
    with pytest.raises(ReviewError, match="no se pisa"):
        review.restore(video, backup)
    with pytest.raises(ReviewError, match="no es de este video"):
        review.restore(video, "/etc/passwd")


def test_unknown_videos_and_missing_files_are_refused(setup, tmp_path):
    review, _, video = setup

    with pytest.raises(ReviewError, match="no está en la base"):
        review.review(tmp_path / "otro.mkv")
    with pytest.raises(ReviewError, match="no hay subtítulo dudoso"):
        review.accept(video)
    with pytest.raises(ReviewError, match="no hay subtítulo dudoso"):
        review.reject(video)


def test_nothing_happens_while_a_pass_is_running(setup):
    review, _, video = setup
    path = uncertain(video)

    with exclusive_lock(review.lock_path), pytest.raises(ReviewError, match="pasada"):
        review.accept(video)

    assert path.exists()
