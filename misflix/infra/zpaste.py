from __future__ import annotations

from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from misflix.infra.filesystem import part_number
from misflix.infra.soup import attr

_HOSTS = {"zpaste.net", "www.zpaste.net"}


def is_zpaste_url(url: str) -> bool:
    """Indica si `url` es un paste de zpaste.net (con o sin `www.`).

    Args:
        url: Url a revisar.

    Returns:
        True si apunta a zpaste.net.
    """
    return urlsplit(url).netloc.lower() in _HOSTS


def parse_paste_links(html: str) -> list[str]:
    """Links de un paste de zpaste ya desbloqueado.

    zpaste muestra el contenido de un paste solo en la respuesta al formulario
    "Verify & Continue", que exige un Turnstile recien resuelto en un navegador
    real. Un GET posterior a la misma url vuelve a mostrar el formulario aunque
    la sesion ya lo haya pasado (verificado en vivo 2026-11-29), asi que no hay
    forma de pedirle los links al sitio por fuera del navegador. En la pagina
    desbloqueada, los links son los `<a href>` de `div#zPaste-links`; la pagina
    bloqueada no trae ese bloque.

    Args:
        html: Pagina de zpaste (bloqueada o desbloqueada).

    Returns:
        Los links http(s) del paste, sin repetir y ordenados por numero de
        parte (`partN`); los que no traen numero de parte van al final, en el
        orden en que aparecen. Vacio si `html` no es un paste desbloqueado.
    """
    soup = BeautifulSoup(html, "lxml")
    container = soup.select_one("#zPaste-links")
    if container is None:
        return []

    links: list[str] = []
    for anchor in container.select("a[href]"):
        href = attr(anchor, "href").strip()
        if href.startswith(("http://", "https://")) and href not in links:
            links.append(href)

    links.sort(key=lambda url: (part_number(url) is None, part_number(url) or 0))
    return links
