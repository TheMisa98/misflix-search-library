"""Fixtures para toda la suite."""

from __future__ import annotations

import pytest

from misflix.cli import download
from misflix.config.settings import get_settings
from misflix.core.services.download_tracking import DownloadTracker


@pytest.fixture(autouse=True)
def no_real_database(monkeypatch):
    """Ningun test escribe en la base real del usuario.

    La configuracion del usuario (`~/.config/misflix/.env`) trae
    `MISFLIX_DATABASE_URL`: sin esto, un test que llegara a un flujo de descarga
    registraria la descarga en el PostgreSQL de verdad.
    """
    monkeypatch.delenv("MISFLIX_DATABASE_URL", raising=False)
    get_settings.cache_clear()
    download.download_tracker.cache_clear()
    monkeypatch.setattr(download, "download_tracker", lambda: DownloadTracker(None))
    yield
    get_settings.cache_clear()
