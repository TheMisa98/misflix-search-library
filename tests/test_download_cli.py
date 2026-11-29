import time

import pytest
import typer

from misflix.cli import download
from misflix.cli.download import (
    _collect_links_via_browser,
    _download,
    _parse_code_from_url,
    _try_resolve_without_browser,
    run_with_retry,
)
from misflix.core.models import DownloadOption, Media, MediaKind
from misflix.infra.downloader import DownloadError


def test_parse_code_from_url_extracts_season_and_episode():
    url = "https://www.mediafire.com/file/fcashd3cwglxqdm/RCKYMRTS01E01_ZL.rar/file"

    assert _parse_code_from_url(url) == (1, 1)


def test_parse_code_from_url_handles_two_digit_numbers():
    url = "https://www.mediafire.com/file/xyz/ShowS12E09_ZL.rar/file"

    assert _parse_code_from_url(url) == (12, 9)


def test_parse_code_from_url_returns_none_without_a_code():
    url = "https://www.mediafire.com/file/xyz/random_upload.rar/file"

    assert _parse_code_from_url(url) is None


class FakeResponse:
    def __init__(self, url: str):
        self.url = url


class FakeHttpClient:
    def __init__(self, response: FakeResponse | None):
        self._response = response

    def try_get(self, url: str) -> FakeResponse | None:
        return self._response


class FakeProvider:
    def __init__(self, http=None):
        self.http = http


def test_try_resolve_without_browser_returns_url_when_probe_lands_on_mediafire():
    option = DownloadOption(label="MEDIAFIRE", url="https://anomizador.zona-leros.com/l?hs=x")
    provider = FakeProvider(http=FakeHttpClient(FakeResponse("https://www.mediafire.com/file/abc/ep.rar/file")))

    assert _try_resolve_without_browser(provider, option) == ["https://www.mediafire.com/file/abc/ep.rar/file"]


def test_try_resolve_without_browser_returns_none_when_probe_fails():
    option = DownloadOption(label="MEDIAFIRE", url="https://anomizador.zona-leros.com/l?hs=x")
    provider = FakeProvider(http=FakeHttpClient(None))

    assert _try_resolve_without_browser(provider, option) is None


def test_try_resolve_without_browser_returns_none_when_probe_lands_elsewhere():
    option = DownloadOption(label="MEGA", url="https://anomizador.zona-leros.com/l?hs=x")
    provider = FakeProvider(http=FakeHttpClient(FakeResponse("https://mega.nz/file/abc123")))

    assert _try_resolve_without_browser(provider, option) is None


def test_try_resolve_without_browser_returns_none_without_a_try_get_method():
    option = DownloadOption(label="MEDIAFIRE", url="https://anomizador.zona-leros.com/l?hs=x")
    provider = FakeProvider(http=object())

    assert _try_resolve_without_browser(provider, option) is None


def test_try_resolve_without_browser_returns_none_without_an_http_client():
    option = DownloadOption(label="MEDIAFIRE", url="https://anomizador.zona-leros.com/l?hs=x")

    assert _try_resolve_without_browser(FakeProvider(), option) is None


class FakeMediaProvider:
    def __init__(self, media: Media):
        self._media = media

    def get_media(self, media_id: str) -> Media:
        return self._media


def _make_media(kind: MediaKind) -> Media:
    return Media(id="x", title="X", kind=kind, source="a", page_url="http://example.com")


def test_download_runs_the_flow_when_the_kind_matches(monkeypatch):
    media = _make_media(MediaKind.MOVIE)
    monkeypatch.setattr(download, "get_provider", lambda source: FakeMediaProvider(media))
    calls = []
    monkeypatch.setattr(download, "run_download_flow", lambda provider, m: calls.append(m))

    _download("a", "x", kinds={MediaKind.MOVIE, MediaKind.SERIES}, expected="una película o serie")

    assert calls == [media]


def test_download_rejects_a_mismatched_kind(monkeypatch, capsys):
    media = _make_media(MediaKind.BOOK)
    monkeypatch.setattr(download, "get_provider", lambda source: FakeMediaProvider(media))
    calls = []
    monkeypatch.setattr(download, "run_download_flow", lambda provider, m: calls.append(m))

    with pytest.raises(typer.Exit):
        _download("a", "x", kinds={MediaKind.MOVIE, MediaKind.SERIES}, expected="una película o serie")

    assert calls == []
    assert "es libro, no una película o serie" in capsys.readouterr().out


def test_run_with_retry_returns_the_result_without_asking_when_it_succeeds(monkeypatch):
    monkeypatch.setattr(
        download.prompts, "confirm", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no deberia preguntar"))
    )

    assert run_with_retry(lambda: "ok", description="X") == "ok"


def test_run_with_retry_retries_once_confirmed_and_returns_the_second_attempt(monkeypatch):
    monkeypatch.setattr(download.prompts, "confirm", lambda *a, **k: True)
    attempts = iter([DownloadError("timeout"), "ok"])

    def action():
        result = next(attempts)
        if isinstance(result, Exception):
            raise result
        return result

    assert run_with_retry(action, description="X") == "ok"


def test_run_with_retry_gives_up_when_the_user_declines(monkeypatch):
    monkeypatch.setattr(download.prompts, "confirm", lambda *a, **k: False)

    def action():
        raise DownloadError("timeout")

    assert run_with_retry(action, description="X") is None


def test_run_with_retry_pauses_and_resumes_a_shared_progress_bar(monkeypatch):
    monkeypatch.setattr(download.prompts, "confirm", lambda *a, **k: False)
    events: list[str] = []

    class FakeProgress:
        def stop(self):
            events.append("stop")

        def start(self):
            events.append("start")

    def action():
        raise DownloadError("timeout")

    run_with_retry(action, description="X", progress=FakeProgress())

    assert events == ["stop", "start"]


class ExplodingHttpClient:
    def try_get(self, url: str) -> FakeResponse | None:
        raise AssertionError("no deberia probar la url")


def test_try_resolve_without_browser_returns_a_decoded_mediafire_link_without_probing():
    option = DownloadOption(
        label="MEDIAFIRE", url="https://www.mediafire.com/file/abc/ep.rar/file", opens_externally=True
    )

    assert _try_resolve_without_browser(FakeProvider(http=ExplodingHttpClient()), option) == [
        "https://www.mediafire.com/file/abc/ep.rar/file"
    ]


def test_try_resolve_without_browser_skips_the_probe_for_a_zpaste_paste():
    option = DownloadOption(label="MEDIAFIRE", url="https://zpaste.net/p/abc12", opens_externally=True)

    assert _try_resolve_without_browser(FakeProvider(http=ExplodingHttpClient()), option) is None


class FakeBrowserService:
    def __init__(self, cached_links: list[str]):
        self.opened: list[str] = []
        self.cache_queries: list[tuple[str, float]] = []
        self._cached_links = cached_links

    def download(self, media, option, dest_dir, filename_stem=None, on_progress=None):
        self.opened.append(option.url)
        return None

    def links_from_browser_cache(self, page_url: str, since: float) -> list[str]:
        self.cache_queries.append((page_url, since))
        return self._cached_links


ZPASTE_OPTION = DownloadOption(label="MEDIAFIRE", url="https://zpaste.net/p/abc12", opens_externally=True)
CACHED_LINKS = [
    "https://www.mediafire.com/file/a/x.part1.rar/file",
    "https://www.mediafire.com/file/b/x.part2.rar/file",
]


def test_collect_links_via_browser_takes_zpaste_links_from_the_browser_cache(monkeypatch, tmp_path):
    service = FakeBrowserService(CACHED_LINKS)
    monkeypatch.setattr(download.prompts, "wait_for_browser_links", lambda check: check())
    monkeypatch.setattr(
        download.prompts, "collect_direct_links", lambda: pytest.fail("no deberia pedir los links a mano")
    )
    before = time.time()

    urls = _collect_links_via_browser(service, _make_media(MediaKind.MOVIE), ZPASTE_OPTION, tmp_path)

    assert urls == CACHED_LINKS
    assert service.opened == ["https://zpaste.net/p/abc12"]
    [(page_url, since)] = service.cache_queries
    assert page_url == "https://zpaste.net/p/abc12"
    assert before <= since <= time.time()


def test_collect_links_via_browser_falls_back_to_pasting_when_nothing_is_detected(monkeypatch, tmp_path):
    service = FakeBrowserService([])
    monkeypatch.setattr(download.prompts, "wait_for_browser_links", lambda check: None)
    monkeypatch.setattr(download.prompts, "collect_direct_links", lambda: ["https://example.com/pegado"])

    urls = _collect_links_via_browser(service, _make_media(MediaKind.MOVIE), ZPASTE_OPTION, tmp_path)

    assert urls == ["https://example.com/pegado"]


def test_collect_links_via_browser_asks_to_paste_directly_for_other_sites(monkeypatch, tmp_path):
    service = FakeBrowserService(CACHED_LINKS)
    option = DownloadOption(label="MEGA", url="https://anomizador.zona-leros.com/l?hs=aaa", opens_externally=True)
    monkeypatch.setattr(
        download.prompts, "wait_for_browser_links", lambda check: pytest.fail("no deberia esperar la cache")
    )
    monkeypatch.setattr(download.prompts, "collect_direct_links", lambda: ["https://example.com/pegado"])

    urls = _collect_links_via_browser(service, _make_media(MediaKind.MOVIE), option, tmp_path)

    assert urls == ["https://example.com/pegado"]
    assert service.opened == ["https://anomizador.zona-leros.com/l?hs=aaa"]


def test_run_with_retry_explains_the_failure_in_spanish(monkeypatch, capsys):
    import httpx

    monkeypatch.setattr(download.prompts, "confirm", lambda *a, **k: False)
    request = httpx.Request("GET", "https://www.mediafire.com/file/abc/x.part3.rar/file?action=check")
    error = DownloadError("No se pudo descargar ...: Client error '403 Forbidden' for url ...")
    error.__cause__ = httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))

    def action():
        raise error

    run_with_retry(action, description="La Odisea")

    out = capsys.readouterr().out
    assert "No se pudo descargar La Odisea: el servidor negó el acceso (403)." in out
    assert "developer.mozilla.org" not in out


class RecordingProgress:
    def __init__(self):
        self.tasks: list[str] = []
        self.updates: list[dict] = []

    def add_task(self, description: str, total=None) -> int:
        self.tasks.append(description)
        return len(self.tasks) - 1

    def update(self, task_id: int, **kwargs) -> None:
        self.updates.append(kwargs)


def test_progress_callback_says_what_it_is_waiting_for_until_data_arrives():
    progress = RecordingProgress()

    on_progress = download.progress_callback(progress, "Parte 3/4", waiting="conectando…")
    assert progress.tasks == ["Parte 3/4 [pista]· conectando…[/pista]"]

    on_progress(10, 100)
    on_progress(20, 100)

    descriptions = [update["description"] for update in progress.updates if "description" in update]
    assert descriptions == ["Parte 3/4"]
    assert progress.updates[-1] == {"total": 100, "completed": 20}
