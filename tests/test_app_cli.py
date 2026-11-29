from __future__ import annotations

from typer.testing import CliRunner

from misflix.cli import app as app_module

runner = CliRunner()


def test_no_arguments_opens_the_menu(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(app_module.home, "run", lambda: calls.append("menu"))

    result = runner.invoke(app_module.app, [])

    assert result.exit_code == 0
    assert calls == ["menu"]


def test_a_subcommand_does_not_open_the_menu(monkeypatch):
    monkeypatch.setattr(app_module.home, "run", lambda: (_ for _ in ()).throw(AssertionError("no deberia abrir")))
    monkeypatch.setattr(app_module.links, "paste", lambda: None)

    assert runner.invoke(app_module.app, ["pegar"]).exit_code == 0


def test_buscar_searches_movies_and_series(monkeypatch):
    seen: list[tuple[str, str | None]] = []
    monkeypatch.setattr(app_module.search, "browse_movies", lambda texto, repo=None: seen.append((texto, repo)))

    result = runner.invoke(app_module.app, ["buscar", "la odisea"])

    assert result.exit_code == 0
    assert seen == [("la odisea", None)]


def test_libro_with_autor_searches_by_author(monkeypatch):
    seen: list[tuple[str, str | None, bool]] = []
    monkeypatch.setattr(
        app_module.search,
        "browse_books",
        lambda texto, repo=None, author=False: seen.append((texto, repo, author)),
    )

    result = runner.invoke(app_module.app, ["libro", "--autor", "asimov", "--repo", "lectulandia"])

    assert result.exit_code == 0
    assert seen == [("asimov", "lectulandia", True)]


def test_config_alone_shows_the_settings(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(app_module.config, "show", lambda: calls.append(1))

    result = runner.invoke(app_module.app, ["config"])

    assert result.exit_code == 0
    assert calls == [1]


def test_help_is_in_spanish_and_lists_the_quick_commands():
    result = runner.invoke(app_module.app, ["-h"])

    assert result.exit_code == 0
    for text in ("Uso rápido", "Más comandos", "Opciones", "buscar", "libro", "pegar", "subs"):
        assert text in result.output
    assert "--install-completion" not in result.output


def test_old_commands_keep_working():
    for command in (["search", "-h"], ["links", "-h"], ["download", "-h"], ["subs", "-h"]):
        assert runner.invoke(app_module.app, command).exit_code == 0
