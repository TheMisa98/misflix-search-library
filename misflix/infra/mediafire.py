from __future__ import annotations

import httpx
from bs4 import BeautifulSoup

from misflix.infra.cloudflare import CloudflareHttpClient
from misflix.infra.http_client import DEFAULT_HEADERS
from misflix.infra.soup import attr


class MediaFireResolveError(RuntimeError):
    """No se encontro el boton de descarga en la pagina de Mediafire."""


def is_mediafire_url(url: str) -> bool:
    """Indica si `url` apunta a mediafire.com.

    Args:
        url: Url a revisar.

    Returns:
        True si es un link de mediafire.com.
    """
    return "mediafire.com" in url


def resolve_direct_url(page_url: str) -> str:
    """Resuelve la pagina de un archivo de Mediafire a su link directo de descarga.

    Mediafire no esta detras de Cloudflare: la pagina del archivo trae el
    link directo (`download*.mediafire.com`) en el boton `#downloadButton`.

    Args:
        page_url: Url de la pagina del archivo en Mediafire.

    Returns:
        El link directo de descarga.

    Raises:
        MediaFireResolveError: Si el link esta caido (dominio caido, timeout,
            404) o el archivo ya no esta disponible (la pagina carga pero sin
            boton de descarga — Mediafire la reemplaza por un aviso de "file
            no longer available"). Se tira la misma excepcion en los dos
            casos para que el llamador solo tenga que manejar una.
    """
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, timeout=15.0, follow_redirects=True) as client:
            response = client.get(page_url)
            if _is_cloudflare_challenge(response):
                html = _fetch_behind_cloudflare(page_url)
            else:
                response.raise_for_status()
                html = response.text
    except httpx.HTTPError as exc:
        raise MediaFireResolveError(f"No se pudo acceder a {page_url}: {exc}") from exc

    soup = BeautifulSoup(html, "lxml")
    button = soup.select_one("a#downloadButton[href]")
    if not button:
        raise MediaFireResolveError(f"El link parece caido o el archivo ya no esta disponible en Mediafire: {page_url}")
    return attr(button, "href")


def _is_cloudflare_challenge(response: httpx.Response) -> bool:
    """Indica si Mediafire respondio con un Cloudflare Managed Challenge.

    Tras bajar varios GB seguidos desde la misma IP, Mediafire redirige la
    pagina del archivo a `?action=check` y Cloudflare la desafia (403 con
    `cf-mitigated: challenge`). Verificado en vivo 2026-11-29: el navegador
    lo pasaba solo pero httpx quedaba en 403 en cada reintento.

    Args:
        response: Respuesta de httpx a la pagina del archivo.

    Returns:
        True si la respuesta es el desafio de Cloudflare.
    """
    return response.status_code == 403 and response.headers.get("cf-mitigated") == "challenge"


def _fetch_behind_cloudflare(page_url: str) -> str:
    """Pide la pagina reutilizando la `cf_clearance` del navegador del usuario.

    Si la cookie no alcanza, `CloudflareHttpClient` abre el navegador para
    que el usuario resuelva el desafio y reintenta solo.

    Args:
        page_url: Url de la pagina del archivo en Mediafire.

    Returns:
        El HTML de la pagina ya sin desafio.

    Raises:
        MediaFireResolveError: Si sigue bloqueada o la request falla.
    """
    try:
        return CloudflareHttpClient("mediafire.com").get(page_url).text
    except Exception as exc:  # CloudflareBlockedError, curl_cffi HTTPError, red
        raise MediaFireResolveError(f"No se pudo acceder a {page_url}: {exc}") from exc
