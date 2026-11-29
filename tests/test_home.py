from __future__ import annotations

import pytest

from misflix.cli import home


def queue_choices(monkeypatch, choices: list[int | None]) -> None:
    pending = iter(choices)
    monkeypatch.setattr(home.prompts, "choose_from_list", lambda *a, **k: next(pending))


def test_menu_runs_the_chosen_actions_until_enter(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(home, "_ACTIONS", [("Uno", lambda: calls.append("uno")), ("Dos", lambda: calls.append("dos"))])
    queue_choices(monkeypatch, [1, 0, None])

    home.run()

    assert calls == ["dos", "uno"]


def test_ctrl_c_inside_an_action_goes_back_to_the_menu(monkeypatch):
    calls: list[str] = []

    def interrupted() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(home, "_ACTIONS", [("Corta", interrupted), ("Sigue", lambda: calls.append("sigue"))])
    queue_choices(monkeypatch, [0, 1, None])

    home.run()

    assert calls == ["sigue"]


@pytest.mark.parametrize("error", [KeyboardInterrupt, EOFError])
def test_ctrl_c_or_end_of_input_at_the_menu_just_exits(monkeypatch, error):
    def interrupted(*args, **kwargs):
        raise error

    monkeypatch.setattr(home.prompts, "choose_from_list", interrupted)

    home.run()


def test_search_actions_do_nothing_when_the_query_is_left_empty(monkeypatch):
    monkeypatch.setattr(home.prompts, "ask_text", lambda question: None)
    monkeypatch.setattr(home.search, "browse_movies", lambda *a, **k: pytest.fail("no deberia buscar"))
    monkeypatch.setattr(home.search, "browse_books", lambda *a, **k: pytest.fail("no deberia buscar"))

    home._search_movies()
    home._search_books()
    home._search_author()


def test_author_action_searches_by_author(monkeypatch):
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(home.prompts, "ask_text", lambda question: "asimov")
    monkeypatch.setattr(
        home.search, "browse_books", lambda query, source=None, author=False: seen.append((query, author))
    )

    home._search_author()

    assert seen == [("asimov", True)]
