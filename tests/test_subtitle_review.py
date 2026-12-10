from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from misflix.core.services import subtitle_service
from misflix.core.services.subtitle_service import ReviewError, SubtitleReview, SubtitleStatus
from misflix.core.subtitles.srt import format_srt, parse_srt
from misflix.core.subtitles.sync import Alignment, ReferenceKind, SyncReport, SyncVerdict
from misflix.infra.process_lock import exclusive_lock
from misflix.infra.subtitle_store import SubtitleStore, VideoRecord
from tests.test_subtitle_service import ENGLISH, OTHER_EPISODE, SPANISH, shifted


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


def with_reference(tmp_path, video: Path, store: SubtitleStore) -> SubtitleReview:
    """Una revision con la referencia (subtitulo ingles) ya extraida en la cache, como la deja una pasada."""
    cache = tmp_path / "cache"
    folder = subtitle_service._reference_folder(cache, video)
    folder.mkdir(parents=True)
    stat = video.stat()
    meta = {"version": subtitle_service._REFERENCE_CACHE_VERSION, "size": stat.st_size, "mtime": stat.st_mtime}
    (folder / "meta.json").write_text(json.dumps(meta))
    (folder / "referencia.srt").write_text(format_srt(ENGLISH))
    return SubtitleReview(store, tmp_path / "respaldo", tmp_path / "subs.lock", cache)


def write_uncertain(video: Path, cues) -> Path:
    path = video.with_name(f"{video.stem}.es.dudoso.srt")
    path.write_text(format_srt(cues))
    return path


def test_preview_says_a_shifted_subtitle_can_be_adjusted(setup, tmp_path):
    _, store, video = setup
    review = with_reference(tmp_path, video, store)
    write_uncertain(video, shifted(SPANISH, 2.5))

    preview = review.preview(video)

    assert preview.verdict == "corregible" and preview.can_adjust
    assert preview.offset is not None and abs(preview.offset + 2.5) < 0.6
    assert "desfasado" in preview.advice and len(preview.lines) == 8
    assert all(line.reference for line in preview.lines)


def test_preview_of_a_subtitle_from_another_video_says_reject(setup, tmp_path):
    _, store, video = setup
    review = with_reference(tmp_path, video, store)
    write_uncertain(video, OTHER_EPISODE)

    preview = review.preview(video)

    assert preview.verdict in ("no_coincide", "dudoso") and not preview.can_adjust


def test_preview_without_cached_reference_still_shows_lines(setup):
    review, _, video = setup
    write_uncertain(video, SPANISH)

    preview = review.preview(video, samples=3)

    assert preview.verdict is None and len(preview.lines) == 3 and preview.lines[0].reference is None
    assert "a ojo" in preview.advice


def test_adjust_writes_the_aligned_subtitle_and_backs_up_the_original(setup, tmp_path):
    _, store, video = setup
    review = with_reference(tmp_path, video, store)
    uncertain = write_uncertain(video, shifted(SPANISH, 2.5))

    review.adjust(video)

    confirmed = video.with_name(f"{video.stem}.es.srt")
    record = store.get_video(video)
    assert not uncertain.exists() and confirmed.exists()
    assert abs(parse_srt(confirmed.read_text())[5].start - SPANISH[5].start) < 0.6
    assert record.status == SubtitleStatus.FIXED and record.detail.startswith("ajustado a mano")
    assert store.actions(video)[0].action == "ajustado"


def test_adjust_refuses_without_a_safe_alignment(setup, tmp_path):
    _, store, video = setup
    review = with_reference(tmp_path, video, store)
    write_uncertain(video, OTHER_EPISODE)

    with pytest.raises(ReviewError, match="ajuste seguro"):
        review.adjust(video)


def test_an_empty_uncertain_subtitle_is_flagged_for_rejection(setup):
    review, _, video = setup
    path = video.with_name(f"{video.stem}.es.dudoso.srt")
    path.write_text("\n")

    preview = review.preview(video)

    assert preview.file == path and preview.lines == [] and "vacío" in preview.advice


def test_a_senseless_alignment_keeps_the_original_times():
    report = SyncReport(
        verdict=SyncVerdict.UNCERTAIN,
        reference=ReferenceKind.SPEECH,
        score=0.0,
        in_sync_fraction=0.0,
        alignment=Alignment(1.0, tuple(-100_000.0 for _ in SPANISH)),
        dialogue=tuple(SPANISH),
    )

    kept = subtitle_service._uncertain_cues(SPANISH, report)

    assert len(kept) == len(SPANISH) and kept[3].start == SPANISH[3].start


def test_deleted_videos_are_forgotten_but_not_with_the_disk_unmounted(tmp_path):
    store = SubtitleStore(tmp_path / "subs.db")
    movies, series = tmp_path / "Peliculas", tmp_path / "Series"
    (series / "Grimm" / "Season 5").mkdir(parents=True)
    movies.mkdir()
    kept = movies / "Peli (2020).mkv"
    kept.write_bytes(b"v")
    gone = series / "Grimm" / "Season 5" / "Grimm.S05E09.mp4"
    for path in (kept, gone):
        store.put_video(VideoRecord(path=str(path), size=1, mtime=1.0, status="dudoso"))
    store.add_attempt(gone, "subdivx", "1", "dudoso", 0.1, 3)

    # el disco "desmontado": la carpeta de series no existe
    assert subtitle_service.forget_missing(store, [tmp_path / "no-montado"]) == 0
    assert store.get_video(gone) is not None

    assert subtitle_service.forget_missing(store, [movies, series]) == 1
    assert store.get_video(gone) is None and store.get_video(kept) is not None
    assert store.attempts(gone)  # la historia se conserva


def test_review_can_forget_deleted_videos_right_away(setup, tmp_path):
    review, store, video = setup
    other = video.with_name("Borrada (2019).mkv")
    store.put_video(VideoRecord(path=str(other), size=1, mtime=1.0, status="no_encontrado"))

    assert review.forget_missing(video.parent, tmp_path / "Series") == 1
    assert store.get_video(other) is None and store.get_video(video) is not None


def test_leftover_subtitles_of_a_deleted_video_go_to_the_backup(setup, tmp_path):
    review, store, video = setup
    gone = video.with_name("Borrada (2019).mkv")
    leftover = video.with_name("Borrada (2019).es.dudoso.srt")
    leftover.write_text("1\n00:00:01,000 --> 00:00:02,000\nHola\n")
    store.put_video(VideoRecord(path=str(gone), size=1, mtime=1.0, status="dudoso"))

    assert review.forget_missing(video.parent, tmp_path / "Series") == 1

    assert not leftover.exists()
    [backup] = store.backups(gone)
    assert Path(backup.backup).read_text().endswith("Hola\n") and backup.detail == "el video ya no está"


def episode_setup(tmp_path):
    """Un episodio con su .srt en español sin etiqueta y dos candidatos probados en la cache."""
    season = tmp_path / "Show" / "Season 01"
    season.mkdir(parents=True)
    video = season / "Show.S01E02.mkv"
    video.write_bytes(b"video")
    own = season / "Show.S01E02.srt"
    own.write_text(format_srt(SPANISH))
    store = SubtitleStore(tmp_path / "subs.db")
    store.put_video(VideoRecord(path=str(video), size=5, mtime=1.0, status="dudoso", detail="no concluyente"))
    cache = tmp_path / "cache"
    downloads = cache / "subs" / "descargas"
    downloads.mkdir(parents=True)
    pack = io.BytesIO()
    with zipfile.ZipFile(pack, "w") as archive:
        archive.writestr("Show.S01E01.srt", format_srt(OTHER_EPISODE))
        archive.writestr("Show.S01E02.srt", format_srt(shifted(SPANISH, 1.0)))
    (downloads / "subdivx-555.bin").write_bytes(pack.getvalue())
    (downloads / "subdivx-555.name").write_text("pack.zip")
    store.add_attempt(video, "subdivx", "555", "dudoso", 0.13, 3)
    store.add_attempt(video, "subdivx", "777", "dudoso", 0.40, 3)  # no esta en la cache: no se ofrece
    store.add_attempt(video, "subdivx", "555@S01E01", "no_coincide", 0.01, 3)
    review = SubtitleReview(store, tmp_path / "respaldo", tmp_path / "subs.lock", cache / "subs")
    return review, store, video, own


def test_choices_offer_the_own_subtitle_first_then_cached_candidates_by_score(tmp_path):
    review, _, video, _ = episode_setup(tmp_path)

    keys = [choice.key for choice in review.choices(video)]

    assert keys == ["junto:Show.S01E02.srt", "candidato:subdivx:555", "candidato:subdivx:555@S01E01"]
    preview = review.preview(video)
    assert preview.key == "junto:Show.S01E02.srt" and preview.lines and preview.label.startswith("Show.S01E02.srt")


def test_a_cached_pack_gives_the_file_of_this_episode_or_the_one_it_was_tried_as(tmp_path):
    review, _, video, _ = episode_setup(tmp_path)

    mine = review.choice_cues(video, "candidato:subdivx:555")
    neighbour = review.choice_cues(video, "candidato:subdivx:555@S01E01")

    assert mine[0].start == SPANISH[0].start + 1.0
    assert neighbour[0].start == OTHER_EPISODE[0].start
    with pytest.raises(ReviewError, match="no es de este video"):
        review.choice_cues(video, "candidato:subdivx:999")


def test_using_the_own_subtitle_keeps_its_content_and_marks_it_resolved(tmp_path):
    review, store, video, own = episode_setup(tmp_path)
    before = own.read_text()

    review.use(video, "junto:Show.S01E02.srt")

    tagged = video.with_name("Show.S01E02.es.srt")
    record = store.get_video(video)
    assert tagged.read_text() == before  # mismo archivo, solo cambia el nombre
    assert record.status == SubtitleStatus.IN_SYNC and record.subtitle_path == str(tagged)


def test_using_a_candidate_writes_it_and_backs_up_the_own_one(tmp_path):
    review, store, video, own = episode_setup(tmp_path)

    review.use(video, "candidato:subdivx:555")

    written = video.with_name("Show.S01E02.es.srt")
    assert written.exists() and not own.exists()
    assert parse_srt(written.read_text())[0].start == SPANISH[0].start + 1.0
    assert Path(store.backups(video)[0].backup).name == "Show.S01E02.srt"
    assert store.get_video(video).detail.startswith("elegido a mano: subdivx #555")


def resolved(tmp_path, content, status="ok", name="Peli (2020)"):
    store = SubtitleStore(tmp_path / "subs.db")
    video = tmp_path / f"{name}.mkv"
    video.write_bytes(b"v")
    sub = tmp_path / f"{name}.srt"
    sub.write_text(format_srt(content))
    record = VideoRecord(path=str(video), size=1, mtime=1.0, status=status, subtitle_path=str(sub))
    store.put_video(record)
    return store, video, sub, record


def test_a_resolved_spanish_subtitle_without_language_gets_es(tmp_path):
    store, video, sub, record = resolved(tmp_path, SPANISH)

    target = subtitle_service.tag_spanish(store, record)

    assert target == video.with_name("Peli (2020).es.srt") and target.exists() and not sub.exists()
    assert store.get_video(video).subtitle_path == str(target)
    assert store.actions(video)[0].action == "etiquetado"
    assert subtitle_service.tag_spanish(store, store.get_video(video)) is None  # ya esta


def test_english_unresolved_or_already_tagged_are_left_alone(tmp_path):
    store, _, sub, record = resolved(tmp_path, ENGLISH)
    assert subtitle_service.tag_spanish(store, record) is None and sub.exists()

    store, video, sub, record = (
        resolved(tmp_path / "b", SPANISH, status="dudoso") if (tmp_path / "b").mkdir() is None else None
    )
    assert subtitle_service.tag_spanish(store, record) is None and sub.exists()

    (tmp_path / "c").mkdir()
    store, video, sub, record = resolved(tmp_path / "c", SPANISH)
    existing = video.with_name("Peli (2020).es.srt")
    existing.write_text("otro")
    assert subtitle_service.tag_spanish(store, record) is None and existing.read_text() == "otro"


def test_accepting_the_own_subtitle_renames_it_to_es(tmp_path):
    review, store, video, own = episode_setup(tmp_path)

    message = review.use(video, "junto:Show.S01E02.srt")

    tagged = video.with_name("Show.S01E02.es.srt")
    assert tagged.exists() and not own.exists() and "Show.S01E02.es.srt" in message
    assert store.get_video(video).subtitle_path == str(tagged)


def test_accepting_a_sidecar_moves_the_leftover_uncertain_to_backup(tmp_path):
    review, store, video, own = episode_setup(tmp_path)
    leftover = video.with_name("Show.S01E02.es.dudoso.srt")
    leftover.write_text("\n")

    review.use(video, "junto:Show.S01E02.srt")

    assert not leftover.exists()
    assert any(a.detail.startswith("sobrante al aceptar") for a in store.backups(video))
