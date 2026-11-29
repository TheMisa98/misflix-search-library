from __future__ import annotations

from collections.abc import Iterator

import httpx
from curl_cffi.requests.exceptions import HTTPError as CurlHTTPError

from misflix.infra.antupload import AntuploadResolveError
from misflix.infra.cloudflare import CloudflareBlockedError
from misflix.infra.mediafire import MediaFireResolveError

_STATUS_REASONS = {
    401: "el servidor pidió iniciar sesión",
    403: "el servidor negó el acceso",
    404: "el archivo ya no existe",
    410: "el archivo ya no existe",
    429: "demasiadas solicitudes seguidas, conviene esperar un rato",
}
_MAX_CHAIN = 10


def describe_link_error(exc: BaseException) -> str:
    """Motivo legible, en español, de por que fallo una descarga.

    Los errores de un link caido o una conexion cortada envuelven la
    excepcion de la libreria HTTP, cuyo texto sale en ingles, con la url
    completa y un link a la documentacion de MDN (verificado en vivo: asi se
    veia un 403 de Mediafire en pantalla). Esto busca la causa real en la
    cadena de excepciones y la resume en una frase corta.

    Args:
        exc: Excepcion atrapada (tipicamente una de `LINK_ERRORS`).

    Returns:
        Una frase sin punto final, ej. "el servidor negó el acceso (403)". Si
        no se reconoce la causa, el texto de `exc` tal cual.
    """
    for cause in _chain(exc):
        status = _status_code(cause)
        if status is not None:
            reason = _STATUS_REASONS.get(status) or (
                "el servidor falló" if status >= 500 else "el servidor respondió con un error"
            )
            return f"{reason} ({status})"
        if isinstance(cause, httpx.TimeoutException):
            return "el servidor tardó demasiado en responder"
        if isinstance(cause, httpx.ConnectError):
            return "no se pudo conectar con el servidor"
        if isinstance(cause, httpx.TransportError):
            return "se cortó la conexión"
        if isinstance(cause, CloudflareBlockedError):
            return "Cloudflare sigue pidiendo la verificación del navegador"

    if isinstance(exc, MediaFireResolveError):
        return "el archivo ya no está disponible en Mediafire"
    if isinstance(exc, AntuploadResolveError):
        return "no se encontró el botón de descarga del libro"
    return str(exc)


def _chain(exc: BaseException) -> Iterator[BaseException]:
    """`exc` y sus causas (`raise ... from ...`), de afuera hacia adentro.

    Args:
        exc: Excepcion de la que partir.

    Yields:
        Cada excepcion de la cadena, sin repetir y con un tope de largo.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < _MAX_CHAIN:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _status_code(exc: BaseException) -> int | None:
    """Status HTTP de error de `exc`, si es un error de respuesta (httpx o curl_cffi).

    Args:
        exc: Excepcion a revisar.

    Returns:
        El status (400 o mas), o None si `exc` no trae una respuesta con error.
    """
    if not isinstance(exc, httpx.HTTPStatusError | CurlHTTPError):
        return None
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) and status >= 400 else None
