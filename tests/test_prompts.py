from __future__ import annotations

from misflix.core.models import DownloadOption
from misflix.ui import prompts
from misflix.ui.prompts import _format_size, _parse_pasted_links, option_host


def test_option_host_extracts_host_and_drops_quality():
    option = DownloadOption(label="MEGA (1080p)", url="https://example.com/1")

    assert option_host(option) == "MEGA"


def test_option_host_uppercases_a_host_without_quality():
    option = DownloadOption(label="mediafire", url="https://example.com/1")

    assert option_host(option) == "MEDIAFIRE"


def test_option_host_falls_back_to_the_raw_label_when_it_does_not_match():
    option = DownloadOption(label="Servidor desconocido", url="https://example.com/1")

    assert option_host(option) == "SERVIDOR DESCONOCIDO"


def test_format_size_returns_dash_for_unknown_size():
    assert _format_size(None) == "-"


def test_format_size_formats_bytes():
    assert _format_size(500) == "500.0 B"


def test_format_size_formats_gigabytes():
    assert _format_size(1_500_000_000) == "1.4 GB"


def test_format_size_formats_petabytes_for_absurdly_large_values():
    assert _format_size(1024**5) == "1.0 PB"


def test_parse_pasted_links_extracts_urls_from_surrounding_text():
    raw = ["Mira este link:", "https://mediafire.com/file/abc123", "gracias!"]

    assert _parse_pasted_links(raw) == ["https://mediafire.com/file/abc123"]


def test_parse_pasted_links_strips_trailing_punctuation():
    raw = ["(https://mediafire.com/file/abc.rar), listo."]

    assert _parse_pasted_links(raw) == ["https://mediafire.com/file/abc.rar"]


def test_parse_pasted_links_deduplicates_keeping_first_occurrence():
    raw = ["https://mediafire.com/file/part1.rar", "https://mediafire.com/file/part1.rar"]

    assert _parse_pasted_links(raw) == ["https://mediafire.com/file/part1.rar"]


def test_parse_pasted_links_sorts_by_part_number():
    raw = [
        "https://mediafire.com/file.part3.rar",
        "https://mediafire.com/file.part1.rar",
        "https://mediafire.com/file.part2.rar",
    ]

    assert _parse_pasted_links(raw) == [
        "https://mediafire.com/file.part1.rar",
        "https://mediafire.com/file.part2.rar",
        "https://mediafire.com/file.part3.rar",
    ]


def test_parse_pasted_links_puts_links_without_part_number_last_in_paste_order():
    raw = [
        "https://mediafire.com/file.part2.rar",
        "https://mediafire.com/no-part.rar",
        "https://mediafire.com/also-no-part.rar",
    ]

    assert _parse_pasted_links(raw) == [
        "https://mediafire.com/file.part2.rar",
        "https://mediafire.com/no-part.rar",
        "https://mediafire.com/also-no-part.rar",
    ]


def test_parse_pasted_links_returns_empty_list_when_nothing_matches():
    assert _parse_pasted_links(["no hay ningun link aca"]) == []


PART1 = "https://www.mediafire.com/file/a/x.part1.rar/file"
PART2 = "https://www.mediafire.com/file/b/x.part2.rar/file"


def test_wait_for_browser_links_returns_the_links_once_check_finds_them(monkeypatch):
    results = iter([[], [], [PART1, PART2]])
    monkeypatch.setattr(prompts, "_wait_for_line", lambda timeout: None)

    assert prompts.wait_for_browser_links(lambda: next(results), timeout=5, poll_interval=0) == [PART1, PART2]


def test_wait_for_browser_links_gives_up_after_the_timeout(monkeypatch):
    monkeypatch.setattr(prompts, "_wait_for_line", lambda timeout: None)

    assert prompts.wait_for_browser_links(lambda: [], timeout=0, poll_interval=0) is None


def test_wait_for_browser_links_returns_none_when_the_user_just_presses_enter(monkeypatch):
    monkeypatch.setattr(prompts, "_wait_for_line", lambda timeout: "\n")
    monkeypatch.setattr(prompts, "_drain_buffered_lines", lambda: [])

    assert prompts.wait_for_browser_links(lambda: [], timeout=5, poll_interval=0) is None


def test_wait_for_browser_links_takes_links_pasted_while_waiting(monkeypatch):
    monkeypatch.setattr(prompts, "_wait_for_line", lambda timeout: f"\x1b[200~{PART2}\n")
    monkeypatch.setattr(prompts, "_drain_buffered_lines", lambda: [f"{PART1}\x1b[201~\n"])

    assert prompts.wait_for_browser_links(lambda: [], timeout=5, poll_interval=0) == [PART1, PART2]


def queue_answers(monkeypatch, answers: list[str]) -> None:
    pending = iter(answers)
    monkeypatch.setattr(prompts.console, "input", lambda *a, **k: next(pending))


def test_confirm_accepts_spanish_answers_and_uses_the_default_on_enter(monkeypatch):
    queue_answers(monkeypatch, ["", "s", "sí", "no", "quizas", "n"])

    assert prompts.confirm("¿Seguir?") is True
    assert prompts.confirm("¿Seguir?", default=False) is True
    assert prompts.confirm("¿Seguir?", default=False) is True
    assert prompts.confirm("¿Seguir?") is False
    assert prompts.confirm("¿Seguir?") is False  # "quizas" no vale, vuelve a preguntar


def test_confirm_shows_the_hint_literally_instead_of_as_rich_markup(monkeypatch):
    from rich.text import Text

    seen: list[str] = []
    monkeypatch.setattr(prompts.console, "input", lambda prompt="", **k: seen.append(prompt) or "")

    prompts.confirm("¿Seguir?", default=False)

    assert Text.from_markup(seen[0]).plain == "¿Seguir? [s/N] "


def test_ask_number_retries_until_valid_and_falls_back_to_the_default(monkeypatch):
    queue_answers(monkeypatch, ["tres", "0", "3", "", ""])

    assert prompts.ask_number("Temporada") == 3
    assert prompts.ask_number("Primer episodio", default=1) == 1
    assert prompts.ask_number("Temporada") is None


def test_ask_text_returns_none_when_left_empty(monkeypatch):
    queue_answers(monkeypatch, ["  la odisea  ", "   "])

    assert prompts.ask_text("¿Qué buscas?") == "la odisea"
    assert prompts.ask_text("¿Qué buscas?") is None


def test_prompt_choice_goes_back_on_enter_and_retries_on_invalid_input(monkeypatch):
    queue_answers(monkeypatch, ["x", "9", "", "2"])

    assert prompts._prompt_choice("Elige", 3) is None
    assert prompts._prompt_choice("Elige", 3) == 2


def test_choose_from_list_returns_a_zero_based_index(monkeypatch):
    queue_answers(monkeypatch, ["2"])

    assert prompts.choose_from_list("¿Qué quieres hacer?", ["Buscar", "Pegar"]) == 1


def test_choose_option_uses_the_only_option_without_asking(monkeypatch):
    import pytest

    monkeypatch.setattr(prompts.console, "input", lambda *a, **k: pytest.fail("no deberia preguntar"))
    option = DownloadOption(label="MEDIAFIRE (1080p)", url="https://zpaste.net/p/abc12")

    assert prompts.choose_option([option]) is option


def test_choose_option_returns_none_when_going_back(monkeypatch):
    queue_answers(monkeypatch, [""])
    options = [DownloadOption(label="MEGA (1080p)", url="a"), DownloadOption(label="MEDIAFIRE (1080p)", url="b")]

    assert prompts.choose_option(options) is None


def test_choose_season_with_a_single_season_does_not_ask(monkeypatch):
    import pytest

    monkeypatch.setattr(prompts.console, "input", lambda *a, **k: pytest.fail("no deberia preguntar"))

    assert prompts.choose_season([3]) == 3
