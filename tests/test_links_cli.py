from __future__ import annotations

import pytest

from misflix.cli import links


def test_paste_starts_the_flow_for_each_kind(monkeypatch):
    seen: list[object] = []
    monkeypatch.setattr(links, "_insert_movie", lambda: seen.append("pelicula"))
    monkeypatch.setattr(links, "_insert_series", lambda pack: seen.append(("serie", pack)))
    monkeypatch.setattr(links, "_insert_book", lambda: seen.append("libro"))

    for choice in (0, 1, 2, 3, None):
        monkeypatch.setattr(links.prompts, "choose_from_list", lambda *a, _choice=choice, **k: _choice)
        links.paste()

    assert seen == ["pelicula", ("serie", False), ("serie", True), "libro"]


def test_insert_series_stops_when_the_user_goes_back(monkeypatch):
    monkeypatch.setattr(links.prompts, "ask_text", lambda question: "Serie")
    monkeypatch.setattr(links.prompts, "ask_number", lambda question, default=None: None)
    monkeypatch.setattr(links, "_insert_single_episode", lambda *a: pytest.fail("no deberia seguir"))
    monkeypatch.setattr(links, "_insert_season_pack", lambda *a: pytest.fail("no deberia seguir"))

    links._insert_series(pack=False)
    links._insert_series(pack=True)


def test_insert_series_pack_asks_for_the_first_episode(monkeypatch):
    numbers = iter([2, 5])
    seen: list[tuple[str, int, int]] = []
    monkeypatch.setattr(links.prompts, "ask_text", lambda question: "Serie")
    monkeypatch.setattr(links.prompts, "ask_number", lambda question, default=None: next(numbers))
    monkeypatch.setattr(links, "_insert_season_pack", lambda title, season, start: seen.append((title, season, start)))

    links._insert_series(pack=True)

    assert seen == [("Serie", 2, 5)]
