from __future__ import annotations

from pathlib import Path

from misflix.infra.zpaste import is_zpaste_url, parse_paste_links

FIXTURES = Path(__file__).parent / "fixtures" / "zpaste"


def test_is_zpaste_url_accepts_both_hosts():
    assert is_zpaste_url("https://zpaste.net/p/abc12")
    assert is_zpaste_url("https://www.zpaste.net/p/abc12")
    assert is_zpaste_url("https://WWW.ZPASTE.NET/p/abc12")


def test_is_zpaste_url_rejects_other_hosts():
    assert not is_zpaste_url("https://www.mediafire.com/file/abc/x.rar/file")
    assert not is_zpaste_url("https://anomizador.zona-leros.com/l?hs=abc")
    assert not is_zpaste_url("https://notzpaste.net/p/abc12")


def test_parse_paste_links_reads_the_unlocked_paste():
    html = (FIXTURES / "unlocked.html").read_text()

    assert parse_paste_links(html) == [
        "https://www.mediafire.com/file/aaa111/PELPRUEBA_ZL.part1.rar/file",
        "https://www.mediafire.com/file/bbb222/PELPRUEBA_ZL.part2.rar/file",
        "https://www.mediafire.com/file/ccc333/PELPRUEBA_ZL.part3.rar/file",
    ]


def test_parse_paste_links_returns_empty_for_the_locked_page():
    html = (FIXTURES / "locked.html").read_text()

    assert parse_paste_links(html) == []


def test_parse_paste_links_sorts_by_part_and_deduplicates():
    html = """
    <div id="zPaste-links"><p>
      <a href="https://www.mediafire.com/file/c/x.part3.rar/file">3</a>
      <a href="https://www.mediafire.com/file/a/x.part1.rar/file">1</a>
      <a href="https://example.com/sin-parte">extra</a>
      <a href="https://www.mediafire.com/file/a/x.part1.rar/file">1 repetido</a>
      <a href="https://www.mediafire.com/file/b/x.part2.rar/file">2</a>
    </p></div>
    """

    assert parse_paste_links(html) == [
        "https://www.mediafire.com/file/a/x.part1.rar/file",
        "https://www.mediafire.com/file/b/x.part2.rar/file",
        "https://www.mediafire.com/file/c/x.part3.rar/file",
        "https://example.com/sin-parte",
    ]


def test_parse_paste_links_ignores_non_http_links():
    html = '<div id="zPaste-links"><a href="#share">x</a><a href="mailto:a@b.c">y</a></div>'

    assert parse_paste_links(html) == []
