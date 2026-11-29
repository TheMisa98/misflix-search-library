from __future__ import annotations

import gzip
import os
import time
import zlib
from compression import zstd
from pathlib import Path

from misflix.infra.browser_cache import find_cached_responses

_CHUNK_SIZE = 256 * 1024


def write_entry(
    entries_dir: Path,
    name: str,
    url: str,
    body: bytes,
    content_encoding: str | None = None,
    method: str = "POST",
    key_prefix: str = "O^userContextId=1&partitionKey=%28https%2Czpaste.net%29,~1795934680,",
    version: int = 4,
) -> Path:
    """Escribe una entrada de `cache2` con el mismo formato que usa Firefox/Zen.

    Ver el comentario al inicio de `misflix/infra/browser_cache.py`.
    """
    response_head = "HTTP/3 200 \r\ncontent-type: text/html; charset=UTF-8\r\n"
    if content_encoding:
        response_head += f"content-encoding: {content_encoding}\r\n"

    chunk_count = -(-len(body) // _CHUNK_SIZE)
    key = f"{key_prefix}:{url}".encode()
    header = b"".join(value.to_bytes(4, "big") for value in (version, 1, 0, 0, 0, 0, len(key), 0))
    elements = f"request-method\0{method}\0response-head\0{response_head}\0".encode()

    data = body + b"\0\0\0\0" + b"\0\0" * chunk_count + header + key + b"\0" + elements + len(body).to_bytes(4, "big")
    path = entries_dir / name
    path.write_bytes(data)
    return path


def set_mtime(path: Path, timestamp: float) -> None:
    os.utime(path, (timestamp, timestamp))


def test_finds_a_zstd_response_written_after_since(tmp_path):
    html = b"<div id='zPaste-links'>links</div>"
    write_entry(tmp_path, "A", "https://zpaste.net/p/abc12", zstd.compress(html), content_encoding="zstd")

    responses = find_cached_responses("https://zpaste.net/p/abc12", since=time.time() - 60, cache_dirs=[tmp_path])

    assert len(responses) == 1
    assert responses[0].body == html
    assert responses[0].method == "POST"
    assert responses[0].url == "https://zpaste.net/p/abc12"


def test_ignores_entries_older_than_since(tmp_path):
    path = write_entry(tmp_path, "A", "https://zpaste.net/p/abc12", b"viejo")
    set_mtime(path, time.time() - 3600)

    assert find_cached_responses("https://zpaste.net/p/abc12", since=time.time() - 60, cache_dirs=[tmp_path]) == []


def test_ignores_responses_to_other_urls(tmp_path):
    write_entry(tmp_path, "A", "https://zpaste.net/p/otro", b"otro paste")
    write_entry(tmp_path, "B", "https://www.mediafire.com/file/x/y.rar/file", b"mediafire")

    assert find_cached_responses("https://zpaste.net/p/abc12", since=time.time() - 60, cache_dirs=[tmp_path]) == []


def test_matches_with_or_without_www_and_ignores_the_fragment(tmp_path):
    write_entry(tmp_path, "A", "https://www.zpaste.net/p/abc12", b"con www")

    responses = find_cached_responses("https://zpaste.net/p/abc12#share", since=time.time() - 60, cache_dirs=[tmp_path])

    assert [r.body for r in responses] == [b"con www"]


def test_returns_newest_first(tmp_path):
    now = time.time()
    set_mtime(write_entry(tmp_path, "A", "https://zpaste.net/p/abc12", b"primero"), now - 20)
    set_mtime(write_entry(tmp_path, "B", "https://zpaste.net/p/abc12", b"segundo"), now - 10)

    responses = find_cached_responses("https://zpaste.net/p/abc12", since=now - 60, cache_dirs=[tmp_path])

    assert [r.body for r in responses] == [b"segundo", b"primero"]


def test_decodes_gzip_and_both_flavours_of_deflate(tmp_path):
    raw_deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    write_entry(tmp_path, "A", "https://zpaste.net/p/a", gzip.compress(b"gzip"), content_encoding="gzip")
    write_entry(tmp_path, "B", "https://zpaste.net/p/b", zlib.compress(b"zlib"), content_encoding="deflate")
    write_entry(
        tmp_path,
        "C",
        "https://zpaste.net/p/c",
        raw_deflate.compress(b"raw") + raw_deflate.flush(),
        content_encoding="deflate",
    )

    def body_of(url: str) -> bytes:
        return find_cached_responses(url, since=time.time() - 60, cache_dirs=[tmp_path])[0].body

    assert body_of("https://zpaste.net/p/a") == b"gzip"
    assert body_of("https://zpaste.net/p/b") == b"zlib"
    assert body_of("https://zpaste.net/p/c") == b"raw"


def test_skips_unsupported_or_corrupt_encodings(tmp_path):
    write_entry(tmp_path, "A", "https://zpaste.net/p/abc12", b"brotli", content_encoding="br")
    write_entry(tmp_path, "B", "https://zpaste.net/p/abc12", b"no es zstd", content_encoding="zstd")

    assert find_cached_responses("https://zpaste.net/p/abc12", since=time.time() - 60, cache_dirs=[tmp_path]) == []


def test_handles_bodies_spanning_several_chunks(tmp_path):
    body = b"x" * (_CHUNK_SIZE * 2 + 10)
    write_entry(tmp_path, "A", "https://zpaste.net/p/abc12", body)

    responses = find_cached_responses("https://zpaste.net/p/abc12", since=time.time() - 60, cache_dirs=[tmp_path])

    assert [len(r.body) for r in responses] == [len(body)]


def test_reads_keys_without_tags(tmp_path):
    write_entry(tmp_path, "A", "https://zpaste.net/p/abc12", b"sin etiquetas", key_prefix="")

    responses = find_cached_responses("https://zpaste.net/p/abc12", since=time.time() - 60, cache_dirs=[tmp_path])

    assert [r.body for r in responses] == [b"sin etiquetas"]


def test_skips_truncated_or_unknown_entries_without_failing(tmp_path):
    (tmp_path / "vacia").write_bytes(b"")
    (tmp_path / "corta").write_bytes(b"\0\0")
    (tmp_path / "basura").write_bytes(os.urandom(64) + (10_000).to_bytes(4, "big"))
    entry = write_entry(tmp_path, "cortada", "https://zpaste.net/p/abc12", b"a medio escribir")
    entry.write_bytes(entry.read_bytes()[:-10])
    write_entry(tmp_path, "vieja", "https://zpaste.net/p/abc12", b"formato viejo", version=1)

    assert find_cached_responses("https://zpaste.net/p/abc12", since=time.time() - 60, cache_dirs=[tmp_path]) == []


def test_missing_cache_dir_returns_nothing(tmp_path):
    assert find_cached_responses("https://zpaste.net/p/abc12", since=0, cache_dirs=[tmp_path / "no-existe"]) == []
