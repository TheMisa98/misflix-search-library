from __future__ import annotations

from misflix.cli import config
from misflix.config.settings import Settings


def test_show_prints_each_folder_in_a_table(monkeypatch, tmp_path, capsys):
    settings = Settings(
        movies_dir=tmp_path,
        books_dir=tmp_path / "no-existe",
        series_dir=tmp_path,
        state_dir=tmp_path,
        cache_dir=tmp_path,
        config_files=(tmp_path / ".env",),
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(config.prompts.console, "width", 200)

    config.show()

    out = capsys.readouterr().out
    assert "Settings(" not in out
    for text in ("Películas", "Series", "Libros", "MISFLIX_BOOKS_DIR", "Leída de:"):
        assert text in out


def test_show_explains_how_to_configure_when_no_file_was_read(monkeypatch, tmp_path, capsys):
    settings = Settings(
        movies_dir=tmp_path, books_dir=tmp_path, series_dir=tmp_path, state_dir=tmp_path, cache_dir=tmp_path
    )
    monkeypatch.setattr(config, "get_settings", lambda: settings)

    config.show()

    assert "No se leyó ningún archivo de configuración" in capsys.readouterr().out
