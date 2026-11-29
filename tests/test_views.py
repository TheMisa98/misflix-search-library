from __future__ import annotations

from misflix.core.models import Media, MediaKind
from misflix.ui import views


def make_media(title: str) -> Media:
    return Media(id=title, title=title, kind=MediaKind.MOVIE, source="a", page_url="http://example.com")


def test_show_results_returns_everything_when_it_all_fits(monkeypatch):
    monkeypatch.setattr(views.CoverRenderer, "render_grid", lambda self, cards, columns=2: len(cards))

    results = [make_media("A"), make_media("B")]
    shown = views.show_results(results)

    assert shown == (0, 2)


def test_show_results_truncates_to_what_was_actually_rendered(monkeypatch):
    monkeypatch.setattr(views.CoverRenderer, "render_grid", lambda self, cards, columns=2: 1)

    results = [make_media("A"), make_media("B"), make_media("C")]
    shown = views.show_results(results)

    assert shown == (0, 1)


def test_show_results_returns_empty_range_without_results():
    assert views.show_results([]) == (0, 0)


def test_show_results_pages_from_a_given_start_and_numbers_cards_absolutely(monkeypatch):
    seen_card_counts = []

    def fake_render_grid(self, cards, columns=2):
        seen_card_counts.append(len(cards))
        return 1

    monkeypatch.setattr(views.CoverRenderer, "render_grid", fake_render_grid)

    results = [make_media("A"), make_media("B"), make_media("C")]
    shown = views.show_results(results, start=1)

    assert shown == (1, 2)
    # Solo se le pasan a render_grid los resultados desde `start` en adelante.
    assert seen_card_counts == [2]


def test_cards_show_brackets_in_titles_literally_and_the_kind_in_spanish(monkeypatch):
    from rich.console import Console

    from misflix.ui.theme import THEME

    rendered: list[str] = []

    def fake_grid(self, cards, columns=2):
        console = Console(width=80, theme=THEME, record=True, color_system=None)
        for card in cards:
            console.print(card.renderable)
        rendered.append(console.export_text())
        return len(cards)

    monkeypatch.setattr(views.CoverRenderer, "render_grid", fake_grid)
    media = Media(
        id="x",
        title="Peli [latino] [/red]",
        kind=MediaKind.MOVIE,
        source="a",
        page_url="http://example.com",
        author="Autor [bold]",
    )

    views.show_results([media])

    assert "Peli [latino] [/red]" in rendered[0]
    assert "Autor [bold]" in rendered[0]
    assert "Película · a" in rendered[0]
    assert "id:" not in rendered[0]
