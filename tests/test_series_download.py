from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from misflix.core.models import DownloadOption, Media, MediaKind
from misflix.core.ports import ProgressCallback
from misflix.core.services import series_download
from misflix.core.services.download_service import DownloadService
from misflix.core.services.download_tracking import DownloadTracker, ProgressFactory
from misflix.core.services.series_download import SeriesDownloader

SERIES = Media(id="dark", title="Dark", kind=MediaKind.SERIES, source="fake", page_url="")
EPISODES = [
    Media(id=f"dark-{s}x{e}", title=f"Dark {s}x{e}", kind=MediaKind.SERIES, source="fake", page_url="")
    for s, e in [(1, 2), (1, 1), (2, 1)]
]


def option(label: str, url: str, external: bool = True) -> DownloadOption:
    return DownloadOption(label=label, url=url, opens_externally=external)


class FakeProvider:
    name = "fake"
    kinds = {MediaKind.SERIES}

    def __init__(self, options: dict[str, list[DownloadOption]], season_options: list[DownloadOption] | None = None):
        self.options = options
        self.season_options = season_options or []
        self.opened: list[str] = []

    def search(self, query: str) -> list[Media]:
        return []

    def get_media(self, media_id: str) -> Media:
        self.opened.append(media_id)
        return next(e for e in EPISODES if e.id == media_id)

    def get_download_options(self, media: Media) -> list[DownloadOption]:
        return self.options.get(media.id, [])

    def get_seasons(self, series: Media) -> list[int]:
        return [1, 2]

    def get_episodes(self, series: Media) -> list[Media]:
        return list(EPISODES)

    def get_season_download_options(self, series: Media, season: int) -> list[DownloadOption]:
        return self.season_options


class FakeService(DownloadService):
    """Baja "archivos" escribiendo en disco, sin red ni unrar."""

    def __init__(self) -> None:
        super().__init__()
        self.downloaded: list[list[str]] = []

    def download_parts(self, media, urls, dest_dir, folder_name=None, progress_factory=None, completed=None):
        self.downloaded.append(list(urls))
        folder = dest_dir / str(folder_name)
        folder.mkdir(parents=True, exist_ok=True)
        if progress_factory:
            progress_factory(1, len(urls))(10, 10)
        return [folder / "parte.rar"]

    def extract_and_organize(self, folder_name, dest_dir):
        video = dest_dir / folder_name / f"{folder_name}.mkv"
        video.write_bytes(b"video")
        return video


class FakeUI:
    def __init__(self, links: list[str] | None = None, choice: int = 0):
        self.links = links or []
        self.choice = choice
        self.events: list[str] = []
        self.chosen_from: list[list[str]] = []

    def info(self, text: str) -> None:
        self.events.append(f"info: {text}")

    def warn(self, text: str) -> None:
        self.events.append(f"warn: {text}")

    def saved(self, path: Path) -> None:
        self.events.append(f"saved: {path.name}")

    def section(self, text: str) -> None:
        self.events.append(f"section: {text}")

    def choose_option(self, options: list[DownloadOption]) -> DownloadOption | None:
        self.chosen_from.append([o.label for o in options])
        return options[self.choice] if self.choice < len(options) else None

    @contextmanager
    def progress(self, description: str) -> Iterator[ProgressCallback]:
        yield lambda done, total: None

    @contextmanager
    def parts_progress(self) -> Iterator[ProgressFactory]:
        yield lambda index, total: lambda done, total_: None

    def browser_links(self, service, media, option, dest_dir) -> list[str]:
        self.events.append(f"browser: {option.url}")
        return list(self.links)

    def retry[T](self, action: Callable[[], T], description: str, on_error: Callable[[str], None]) -> T | None:
        return action()

    def episode(self, episode: Media) -> None:
        self.events.append(f"episode: {episode.title}")


def downloader(tmp_path: Path, provider: FakeProvider, ui: FakeUI) -> tuple[SeriesDownloader, FakeService]:
    service = FakeService()
    return SeriesDownloader(provider, SERIES, ui, DownloadTracker(None), tmp_path, service), service


def test_episodes_are_downloaded_in_order_reusing_the_first_server(tmp_path):
    mega = "https://www.mediafire.com/file/x"
    provider = FakeProvider(
        {e.id: [option("MEGA (1080p)", "https://zpaste.net/p/a"), option("MEDIAFIRE (720p)", mega)] for e in EPISODES}
    )
    ui = FakeUI(choice=1)
    loader, service = downloader(tmp_path, provider, ui)

    saved = loader.episodes(EPISODES)

    assert [p.name for p in saved] == ["Dark - S01E01.mkv", "Dark - S01E02.mkv", "Dark - S02E01.mkv"]
    assert (tmp_path / "Dark" / "Season 01" / "Dark - S01E01.mkv").exists()
    assert len(ui.chosen_from) == 1  # se eligio una vez; despues reusa MEDIAFIRE
    assert service.downloaded == [[mega]] * 3 and not any(e.startswith("browser") for e in ui.events)


def test_already_downloaded_episodes_are_skipped_without_opening_them(tmp_path):
    season = tmp_path / "Dark" / "Season 01"
    season.mkdir(parents=True)
    (season / "Dark - S01E01.mkv").write_bytes(b"ya")
    provider = FakeProvider({e.id: [option("MEDIAFIRE", "https://www.mediafire.com/file/y")] for e in EPISODES})
    loader, _ = downloader(tmp_path, provider, FakeUI())

    loader.episodes([EPISODES[1]])

    assert provider.opened == []


def test_a_paste_waits_for_the_browser_and_an_episode_without_links_is_skipped(tmp_path):
    provider = FakeProvider({EPISODES[1].id: [option("MEGA", "https://zpaste.net/p/b")]})
    ui = FakeUI(links=[])
    loader, service = downloader(tmp_path, provider, ui)

    assert loader.episodes([EPISODES[1], EPISODES[2]]) == []
    assert "browser: https://zpaste.net/p/b" in ui.events
    assert any("no se consiguieron los links" in e for e in ui.events)
    assert any("sin opciones de descarga" in e for e in ui.events)
    assert service.downloaded == []


def test_a_season_pack_extracts_each_episode_by_its_code(tmp_path):
    links = ["https://www.mediafire.com/file/DARKS01E02.rar", "https://www.mediafire.com/file/DARKS01E01.rar"]
    provider = FakeProvider({}, season_options=[option("MEGA", "https://zpaste.net/p/s")])
    ui = FakeUI(links=links)
    loader, service = downloader(tmp_path, provider, ui)

    saved = loader.season_packs([1])

    assert sorted(p.name for p in saved) == ["Dark - S01E01.mkv", "Dark - S01E02.mkv"]
    assert service.downloaded == [[links[0]], [links[1]]]  # cada .rar por separado


def test_a_complete_season_is_skipped_before_opening_the_browser(tmp_path):
    season = tmp_path / "Dark" / "Season 01"
    season.mkdir(parents=True)
    for name in ("Dark - S01E01.mkv", "Dark - S01E02.mkv"):
        (season / name).write_bytes(b"ya")
    provider = FakeProvider({}, season_options=[option("MEGA", "https://zpaste.net/p/s")])
    ui = FakeUI(links=["x"])
    loader, _ = downloader(tmp_path, provider, ui)

    assert loader.season_packs([1]) == []
    assert any("ya completa (2 episodios)" in e for e in ui.events)
    assert not any(e.startswith("browser") for e in ui.events)


def test_plan_lists_seasons_and_groups_episodes(tmp_path):
    loader, _ = downloader(tmp_path, FakeProvider({}), FakeUI())

    plan = loader.plan()

    assert plan.seasons_with_packs == [1, 2] and sorted(plan.episodes_by_season) == [1, 2]


def test_only_series_with_seasons_can_be_downloaded(tmp_path):
    movie = Media(id="m", title="Peli", kind=MediaKind.MOVIE, source="fake", page_url="")

    with pytest.raises(ValueError):
        SeriesDownloader(FakeProvider({}), movie, FakeUI(), DownloadTracker(None), tmp_path)


def test_option_host_drops_the_quality():
    assert series_download.option_host(option("mega (1080p)", "u")) == "MEGA"
    assert series_download.option_host(option("MEDIAFIRE", "u")) == "MEDIAFIRE"
