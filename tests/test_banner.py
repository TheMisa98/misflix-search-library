from __future__ import annotations

from rich.console import Console, Group
from rich.table import Table
from rich.text import Text

from misflix.ui import banner
from misflix.ui.theme import THEME


def render(width: int) -> str:
    console = Console(width=width, theme=THEME, record=True, color_system=None)
    banner.show_banner(console)
    return console.export_text()


def test_blend_interpolates_between_the_stops():
    assert banner.blend(("#000000", "#ffffff"), 0.0) == "#000000"
    assert banner.blend(("#000000", "#ffffff"), 0.5) == "#808080"
    assert banner.blend(("#000000", "#ffffff"), 1.0) == "#ffffff"
    assert banner.blend(("#000000", "#ff0000", "#ffffff"), 0.5) == "#ff0000"
    assert banner.blend(("#000000", "#ffffff"), 7.0) == "#ffffff"
    assert banner.blend(("#123456",), 0.3) == "#123456"


def test_gradient_text_colors_each_line_from_the_first_to_the_last_stop():
    text = banner.gradient_text(["a", "b", "c"], ("#000000", "#ffffff"))

    styles = [str(span.style) for span in text.spans]
    assert styles == ["bold #000000", "bold #808080", "bold #ffffff"]
    assert text.no_wrap


def test_snorlax_and_logo_are_complete():
    assert len(banner.SNORLAX_LINES) == 20
    assert len(banner.LOGO) == 6


def test_wide_terminals_put_snorlax_next_to_the_logo():
    assert isinstance(banner.build_banner(200), Table)

    lines = render(120).splitlines()
    assert any("⣿" in line and "███" in line for line in lines)


def test_narrower_terminals_stack_the_logo_over_snorlax():
    assert isinstance(banner.build_banner(80), Group)

    out = render(80)
    assert "███" in out and "⣿" in out and banner.TAGLINE in out
    assert not any("⣿" in line and "███" in line for line in out.splitlines())


def test_very_narrow_terminals_only_show_the_name():
    result = banner.build_banner(30)

    assert isinstance(result, Text) and result.plain == "misflix"
