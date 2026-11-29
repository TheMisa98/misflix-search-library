from __future__ import annotations

import httpx
import pytest

from misflix.infra.antupload import AntuploadResolveError
from misflix.infra.cloudflare import CloudflareBlockedError
from misflix.infra.downloader import DownloadError
from misflix.infra.mediafire import MediaFireResolveError
from misflix.infra.net_errors import describe_link_error

URL = "https://www.mediafire.com/file/abc/x.part3.rar/file?action=check"


def wrapped(outer: Exception, cause: BaseException) -> Exception:
    outer.__cause__ = cause
    return outer


def status_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", URL)
    return httpx.HTTPStatusError("boom", request=request, response=httpx.Response(code, request=request))


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (403, "el servidor negó el acceso (403)"),
        (404, "el archivo ya no existe (404)"),
        (429, "demasiadas solicitudes seguidas, conviene esperar un rato (429)"),
        (503, "el servidor falló (503)"),
        (418, "el servidor respondió con un error (418)"),
    ],
)
def test_describes_http_status_errors_behind_a_link_error(code, expected):
    exc = wrapped(MediaFireResolveError(f"No se pudo acceder a {URL}: boom"), status_error(code))

    assert describe_link_error(exc) == expected


def test_describes_network_failures():
    assert describe_link_error(wrapped(DownloadError("x"), httpx.ReadTimeout("timed out"))) == (
        "el servidor tardó demasiado en responder"
    )
    assert describe_link_error(wrapped(DownloadError("x"), httpx.ConnectError("refused"))) == (
        "no se pudo conectar con el servidor"
    )
    assert describe_link_error(wrapped(DownloadError("x"), httpx.RemoteProtocolError("peer closed"))) == (
        "se cortó la conexión"
    )


def test_follows_a_longer_chain_to_the_real_cause():
    inner = wrapped(MediaFireResolveError("intermedio"), CloudflareBlockedError("sigue bloqueado"))

    assert describe_link_error(wrapped(DownloadError("afuera"), inner)) == (
        "Cloudflare sigue pidiendo la verificación del navegador"
    )


def test_describes_errors_without_a_cause():
    assert describe_link_error(MediaFireResolveError("sin boton")) == "el archivo ya no está disponible en Mediafire"
    assert describe_link_error(AntuploadResolveError("sin boton")) == "no se encontró el botón de descarga del libro"
    assert describe_link_error(RuntimeError("algo raro")) == "algo raro"


def test_survives_a_cyclic_chain():
    first = RuntimeError("primero")
    second = RuntimeError("segundo")
    first.__cause__ = second
    second.__cause__ = first

    assert describe_link_error(first) == "primero"
