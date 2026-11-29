from __future__ import annotations

import glob
import gzip
import os
import zlib
from compression import zstd
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

# Caches de disco de los mismos perfiles Firefox-based que `browser_cookies.py`.
_CACHE_GLOBS = [
    "~/.cache/zen/*/cache2/entries",
    "~/.cache/mozilla/firefox/*/cache2/entries",
]

# Formato de una entrada de `cache2` (CacheFileMetadata.cpp de Firefox), verificado
# en vivo 2026-11-29 contra el cache de Zen (version 4 del formato):
#
#   [cuerpo tal como llego por la red, todavia con su Content-Encoding]
#   [uint32: hash de los metadatos]
#   [uint16 por cada bloque de 256 KiB del cuerpo: hash del bloque]
#   [cabecera: 8 x uint32 (version, fetch count, last fetched, last modified,
#    frecency, expiration, tamaño de la clave, flags)]
#   [clave, terminada en NUL]
#   [elementos como pares `nombre\0valor\0` (request-method, response-head, ...)]
#   [uint32: offset donde termina el cuerpo y empiezan los metadatos]
#
# Todos los enteros son big-endian. La clave son etiquetas separadas por coma
# (atributos de origen, id del POST, ...) y al final `:<url>`.
_CHUNK_SIZE = 256 * 1024
_HEADER_SIZE = 32
_KEY_SIZE_OFFSET = 24
_MIN_HEADER_VERSION = 2


@dataclass(frozen=True)
class CachedResponse:
    """Una respuesta HTTP que el navegador guardo en su cache de disco.

    Attributes:
        url: Url de la respuesta.
        method: Metodo de la request (`GET`, `POST`), si la entrada lo guarda.
        body: Cuerpo ya descomprimido segun su `Content-Encoding`.
        modified_at: Ultima escritura de la entrada, en segundos unix.
    """

    url: str
    method: str | None
    body: bytes
    modified_at: float


def find_cached_responses(url: str, since: float, cache_dirs: list[Path] | None = None) -> list[CachedResponse]:
    """Respuestas a `url` que el navegador guardo en su cache desde `since`.

    Sirve para leer lo que el navegador del usuario recibio de una pagina que
    solo un navegador real puede pedir (ej. la respuesta a un formulario con
    Turnstile), sin automatizar el navegador. Una entrada a medio escribir, con
    un formato que no se reconoce o con un `Content-Encoding` que no se sabe
    descomprimir (ej. `br`) se ignora en vez de fallar.

    Args:
        url: Url de la pagina. Se compara sin el fragmento y sin distinguir
            `www.` del dominio pelado.
        since: Solo se miran las entradas escritas desde este momento
            (segundos unix).
        cache_dirs: Carpetas `cache2/entries` a revisar. Por defecto, las
            de todos los perfiles de Zen/Firefox encontrados.

    Returns:
        Las respuestas encontradas, de la mas reciente a la mas vieja.
    """
    target = _normalize_url(url)
    found: list[CachedResponse] = []
    for entries_dir in cache_dirs if cache_dirs is not None else _candidate_cache_dirs():
        for path, modified_at in _recent_entries(entries_dir, since):
            try:
                response = _read_entry(path, modified_at, target)
            except OSError:
                continue
            if response is not None:
                found.append(response)

    found.sort(key=lambda response: response.modified_at, reverse=True)
    return found


def _candidate_cache_dirs() -> list[Path]:
    """Carpetas `cache2/entries` existentes entre los perfiles conocidos.

    Returns:
        Rutas encontradas, en el orden en que aparecen `_CACHE_GLOBS`.
    """
    paths: list[Path] = []
    for pattern in _CACHE_GLOBS:
        expanded = Path(pattern).expanduser()
        paths.extend(Path(p) for p in glob.glob(str(expanded)))
    return paths


def _recent_entries(entries_dir: Path, since: float) -> list[tuple[Path, float]]:
    """Entradas de `entries_dir` escritas desde `since`.

    Un cache tipico tiene decenas de miles de entradas: filtrar por fecha de
    modificacion antes de leer nada deja solo un punado (verificado en vivo:
    ~17.500 entradas se recorren en ~60 ms).

    Args:
        entries_dir: Carpeta `cache2/entries` de un perfil.
        since: Fecha minima de modificacion (segundos unix).

    Returns:
        Tuplas `(ruta, fecha de modificacion)`. Vacio si la carpeta no existe.
    """
    recent: list[tuple[Path, float]] = []
    try:
        with os.scandir(entries_dir) as entries:
            for entry in entries:
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                if entry.is_file() and stat.st_mtime >= since:
                    recent.append((Path(entry.path), stat.st_mtime))
    except OSError:
        return []
    return recent


def _read_entry(path: Path, modified_at: float, target: str) -> CachedResponse | None:
    """Lee una entrada de `cache2` si es una respuesta a `target`.

    Primero lee solo los metadatos del final del archivo y recien si la url
    coincide lee y descomprime el cuerpo, asi una entrada que no interesa (un
    video o una imagen de varios MB) cuesta lo mismo que una chica.

    Args:
        path: Archivo de la entrada.
        modified_at: Fecha de modificacion del archivo.
        target: Url buscada, ya normalizada con `_normalize_url`.

    Returns:
        La respuesta, o None si es de otra url, no tiene el formato esperado
        (a medio escribir, de otra version) o el cuerpo no se pudo descomprimir.

    Raises:
        OSError: Si el archivo no se pudo leer (ej. el navegador lo borro
            entre medio).
    """
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        if size < 4:
            return None
        f.seek(size - 4)
        body_size = int.from_bytes(f.read(4), "big")
        if body_size > size - 4:
            return None
        f.seek(body_size)
        parsed = _parse_metadata(f.read(), body_size)
        if parsed is None:
            return None

        url, elements = parsed
        if _normalize_url(url) != target:
            return None
        f.seek(0)
        raw_body = f.read(body_size)

    body = _decode_body(raw_body, _content_encodings(elements.get("response-head", "")))
    if body is None:
        return None
    return CachedResponse(url=url, method=elements.get("request-method"), body=body, modified_at=modified_at)


def _parse_metadata(metadata: bytes, body_size: int) -> tuple[str, dict[str, str]] | None:
    """Parsea los metadatos de una entrada (ver el formato al inicio del modulo).

    Args:
        metadata: Bytes desde el final del cuerpo hasta el final del archivo
            (incluido el uint32 del offset).
        body_size: Tamaño del cuerpo, para saber cuantos hashes de bloque
            saltear.

    Returns:
        `(url, elementos)`, o None si los metadatos no tienen el formato
        esperado.
    """
    chunk_count = -(-body_size // _CHUNK_SIZE)
    header_start = 4 + 2 * chunk_count
    key_start = header_start + _HEADER_SIZE
    end = len(metadata) - 4
    if key_start > end:
        return None

    version = int.from_bytes(metadata[header_start : header_start + 4], "big")
    key_size_start = header_start + _KEY_SIZE_OFFSET
    key_size = int.from_bytes(metadata[key_size_start : key_size_start + 4], "big")
    key_end = key_start + key_size
    if version < _MIN_HEADER_VERSION or key_end >= end or metadata[key_end] != 0:
        return None

    url = _url_from_key(metadata[key_start:key_end].decode("utf-8", errors="replace"))
    if url is None:
        return None
    return url, _parse_elements(metadata[key_end + 1 : end])


def _url_from_key(key: str) -> str | None:
    """Url de una clave de cache, sin las etiquetas que la preceden.

    Args:
        key: Clave cruda, ej. `O^userContextId=1,~1795934680,:https://zpaste.net/p/x`.

    Returns:
        La url, o None si la clave no termina en una url http(s).
    """
    if key.startswith(":"):
        url = key[1:]
    else:
        _, separator, url = key.partition(",:")
        if not separator:
            return None
    return url if url.startswith(("http://", "https://")) else None


def _parse_elements(raw: bytes) -> dict[str, str]:
    """Parsea los elementos (pares nombre/valor separados por NUL) de los metadatos de una entrada.

    Args:
        raw: Bytes entre el NUL final de la clave y el offset del final.

    Returns:
        Diccionario nombre -> valor.
    """
    fields = raw.decode("utf-8", errors="replace").split("\0")
    return dict(zip(fields[0::2], fields[1::2], strict=False))


def _content_encodings(response_head: str) -> list[str]:
    """`Content-Encoding` de la respuesta, en el orden en que se aplicaron.

    Args:
        response_head: Linea de estado + headers de la respuesta, tal como
            los guarda el elemento `response-head` de la entrada.

    Returns:
        Las codificaciones en minuscula. Vacio si la respuesta no trae ninguna.
    """
    for line in response_head.split("\r\n")[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-encoding":
            return [encoding.strip().lower() for encoding in value.split(",") if encoding.strip()]
    return []


def _decode_body(raw: bytes, encodings: list[str]) -> bytes | None:
    """Deshace el `Content-Encoding` de un cuerpo guardado en cache.

    El navegador guarda el cuerpo tal como llego por la red, comprimido.
    `br` no se soporta (necesitaria una dependencia nueva solo para esto);
    una respuesta asi se ignora y el flujo cae al paso manual.

    Args:
        raw: Cuerpo crudo.
        encodings: Codificaciones aplicadas, en orden (ver `_content_encodings`).

    Returns:
        El cuerpo descomprimido, o None si la codificacion no se soporta o
        los datos estan corruptos/incompletos.
    """
    body = raw
    try:
        for encoding in reversed(encodings):
            if encoding == "identity":
                continue
            if encoding == "zstd":
                body = zstd.decompress(body)
            elif encoding in ("gzip", "x-gzip"):
                body = gzip.decompress(body)
            elif encoding == "deflate":
                body = _inflate(body)
            else:
                return None
    except zstd.ZstdError, OSError, EOFError, zlib.error:
        return None
    return body


def _inflate(raw: bytes) -> bytes:
    """Descomprime `deflate`, con o sin el envoltorio zlib (los servidores usan los dos).

    Args:
        raw: Cuerpo comprimido.

    Returns:
        El cuerpo descomprimido.
    """
    try:
        return zlib.decompress(raw)
    except zlib.error:
        return zlib.decompress(raw, -zlib.MAX_WBITS)


def _normalize_url(url: str) -> str:
    """Forma comparable de `url`: sin fragmento y sin `www.` en el dominio.

    Args:
        url: Url a normalizar.

    Returns:
        `dominio/ruta?query`, con el dominio en minuscula.
    """
    parts = urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.")
    query = f"?{parts.query}" if parts.query else ""
    return f"{host}{parts.path}{query}"
