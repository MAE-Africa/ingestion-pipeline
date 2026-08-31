"""End-to-end v2 parser tests over small synthetic EPUBs — the failure
classes that motivated the rewrite: fragment splitting without duplication,
grouping TOC nodes keeping their own titles, nav docs in subdirectories with
percent-encoded hrefs, metadata selection, and file-scoped note ids.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ingestion.epubparser import parse_epub

_CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


def _opf(manifest: str, spine: str, metadata: str = "") -> str:
    return f"""<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">test-book</dc:identifier>
    {metadata or "<dc:title>Test Book</dc:title><dc:creator>Author One</dc:creator><dc:language>en</dc:language>"}
  </metadata>
  <manifest>{manifest}</manifest>
  <spine>{spine}</spine>
</package>"""


def _write_epub(path: Path, files: dict[str, str]) -> str:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", _CONTAINER)
        for name, content in files.items():
            z.writestr(name, content)
    return str(path)


def _walk(sections):
    for s in sections:
        yield s
        yield from _walk(s["children"])


def test_fragment_splitting_partitions_one_file_without_duplication(tmp_path):
    chapter = """
<html><body>
  <p>Chapter lead-in.</p>
  <h2 id="s1">Section One</h2><p>S1 first.</p><p>S1 second.</p>
  <h2 id="s2">Section Two</h2><p>S2 only.</p>
</body></html>"""
    nav = """
<html><body><nav epub:type="toc"><ol>
  <li><a href="ch.xhtml">Chapter</a>
    <ol><li><a href="ch.xhtml#s1">One</a></li><li><a href="ch.xhtml#s2">Two</a></li></ol>
  </li>
</ol></nav></body></html>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="ch" href="ch.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="ch"/>',
        ),
        "OEBPS/nav.xhtml": nav,
        "OEBPS/ch.xhtml": chapter,
    })
    book = parse_epub(epub).book
    sections = {s.get("title"): s for s in _walk(book["sections"])}
    assert [p["text"] for p in sections["Chapter"]["passages"]] == ["Chapter lead-in."]
    assert [p["text"] for p in sections["One"]["passages"]] == ["Section One", "S1 first.", "S1 second."]
    assert [p["text"] for p in sections["Two"]["passages"]] == ["Section Two", "S2 only."]
    total = sum(len(s["passages"]) for s in _walk(book["sections"]))
    assert total == 6  # every passage exactly once
    assert len(book["spine"]) == 3


def test_grouping_node_keeps_own_title_and_no_href(tmp_path):
    nav = """
<html><body><nav epub:type="toc"><ol>
  <li><span>Part One</span>
    <ol><li><a href="c1.xhtml">Chapter 1</a></li><li><a href="c2.xhtml">Chapter 2</a></li></ol>
  </li>
</ol></nav></body></html>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="c2.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/><itemref idref="c2"/>',
        ),
        "OEBPS/nav.xhtml": nav,
        "OEBPS/c1.xhtml": "<html><body><p>One body.</p></body></html>",
        "OEBPS/c2.xhtml": "<html><body><p>Two body.</p></body></html>",
    })
    book = parse_epub(epub).book
    part = book["sections"][0]
    assert part["title"] == "Part One"
    assert part["passages"] == []
    assert [c["title"] for c in part["children"]] == ["Chapter 1", "Chapter 2"]
    assert [p["text"] for p in part["children"][0]["passages"]] == ["One body."]
    assert len(book["spine"]) == 2


def test_nav_in_subdirectory_with_percent_encoded_hrefs(tmp_path):
    nav = """
<html><body><nav epub:type="toc"><ol>
  <li><a href="../text/ch%201.xhtml">Chapter One</a></li>
</ol></nav></body></html>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="nav" href="nav/toc.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c1" href="text/ch%201.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1"/>',
        ),
        "OEBPS/nav/toc.xhtml": nav,
        "OEBPS/text/ch 1.xhtml": "<html><body><p>Found me.</p></body></html>",
    })
    book = parse_epub(epub).book
    titled = [s for s in _walk(book["sections"]) if s.get("title")]
    assert titled and titled[0]["title"] == "Chapter One"
    assert [p["text"] for p in titled[0]["passages"]] == ["Found me."]


def test_metadata_title_type_creator_roles_and_dates(tmp_path):
    metadata = """
    <dc:title id="t1">The Series</dc:title>
    <dc:title id="t2">The Real Title</dc:title>
    <meta refines="#t2" property="title-type">main</meta>
    <dc:creator id="c1">Jane Author</dc:creator>
    <meta refines="#c1" property="role" scheme="marc:relators">aut</meta>
    <dc:creator id="c2">Terry Translator</dc:creator>
    <meta refines="#c2" property="role" scheme="marc:relators">trl</meta>
    <dc:date>2021-05-03</dc:date>
    <dc:language>en</dc:language>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="c1x" href="c1.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c1x"/>',
            metadata=metadata,
        ),
        "OEBPS/c1.xhtml": "<html><body><p>Body.</p></body></html>",
    })
    book = parse_epub(epub).book
    assert book["metadata"]["title"] == "The Real Title"
    assert book["metadata"]["author"] == "Jane Author"
    assert book["metadata"]["publishedYear"] == 2021


def test_modification_date_never_becomes_published_year(tmp_path):
    metadata = """
    <dc:title>T</dc:title><dc:creator>A</dc:creator><dc:language>en</dc:language>
    <dc:date xmlns:opf="http://www.idpf.org/2007/opf" opf:event="modification">2020-01-01</dc:date>
    <dc:date xmlns:opf="http://www.idpf.org/2007/opf" opf:event="original-publication">1902</dc:date>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="c" href="c.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c"/>',
            metadata=metadata,
        ),
        "OEBPS/c.xhtml": "<html><body><p>Body.</p></body></html>",
    })
    assert parse_epub(epub).book["metadata"]["publishedYear"] == 1902


def test_file_scoped_note_ids_do_not_collide(tmp_path):
    make = lambda label: (
        f'<html><body><p>{label} cites<sup><a epub:type="noteref" href="#n1">1</a></sup>.</p>'
        f'<aside epub:type="footnote" id="n1"><p>Note for {label}.</p></aside></body></html>'
    )
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="b" href="b.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="a"/><itemref idref="b"/>',
        ),
        "OEBPS/a.xhtml": make("Alpha"),
        "OEBPS/b.xhtml": make("Beta"),
    })
    book = parse_epub(epub).book
    assert [n["text"] for n in book["notes"]] == ["Note for Alpha.", "Note for Beta."]
    note_ids = set()
    for s in _walk(book["sections"]):
        for p in s["passages"]:
            for m in p.get("marks", []):
                if m["kind"] == "note":
                    note_ids.add(m["noteId"])
    assert note_ids == {"note-1", "note-2"}


def test_duplicate_toc_targets_yield_one_content_owner(tmp_path):
    nav = """
<html><body><nav epub:type="toc"><ol>
  <li><a href="c.xhtml">Cover Page</a></li>
  <li><a href="c.xhtml">Title Page</a></li>
</ol></nav></body></html>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
            '<item id="c" href="c.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="c"/>',
        ),
        "OEBPS/nav.xhtml": nav,
        "OEBPS/c.xhtml": "<html><body><p>Only body.</p></body></html>",
    })
    book = parse_epub(epub).book
    titled = {s["title"]: s for s in _walk(book["sections"]) if s.get("title")}
    owners = [t for t, s in titled.items() if s["passages"]]
    assert owners == ["Cover Page"]  # first claim wins, no duplication
    assert titled["Title Page"]["passages"] == []  # nav label, not a ghost copy
    assert len(book["spine"]) == 1


def test_orphan_split_continuation_merges_into_preceding_toc_chapter(tmp_path):
    """Calibre sometimes splits one big chapter file into several physical
    files at internal page breaks and only gives the first piece a nav
    entry — the rest must join that chapter's section instead of
    surfacing as their own untitled siblings (real-book regression: Black
    Reconstruction in America's "II. The White Worker" chapter)."""
    nav = """
<html><body><nav epub:type="toc"><ol>
  <li><a href="ch_split_000.xhtml">II. The White Worker</a></li>
</ol></nav></body></html>"""
    opf = f"""<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">test-book</dc:identifier>
    <dc:title>Test Book</dc:title><dc:creator>Author One</dc:creator><dc:language>en</dc:language>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="c0" href="ch_split_000.xhtml" media-type="application/xhtml+xml"/>
    <item id="c1" href="ch_split_001.xhtml" media-type="application/xhtml+xml"/>
    <item id="colo" href="colophon.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="c0"/><itemref idref="c1"/><itemref idref="colo"/>
  </spine>
  <guide>
    <reference href="colophon.xhtml" title="Colophon" type="colophon"/>
  </guide>
</package>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": opf,
        "OEBPS/nav.xhtml": nav,
        "OEBPS/ch_split_000.xhtml": "<html><body><h1>II</h1></body></html>",
        "OEBPS/ch_split_001.xhtml": "<html><body><h1>The White Worker</h1><p>Body text.</p></body></html>",
        "OEBPS/colophon.xhtml": "<html><body><p>Printed by hand.</p></body></html>",
    })
    book = parse_epub(epub).book
    sections = list(_walk(book["sections"]))
    titled = {s["title"]: s for s in sections if s.get("title")}
    assert [p["text"] for p in titled["II. The White Worker"]["passages"]] == [
        "II", "The White Worker", "Body text.",
    ]
    # the unclaimed but guide-classified colophon stays its own section
    untitled = [s for s in sections if not s.get("title")]
    assert [p["text"] for p in untitled[0]["passages"]] == ["Printed by hand."]
    assert len(book["spine"]) == 2


def test_ncx_fallback_with_fragments(tmp_path):
    ncx = """<?xml version="1.0"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <navMap>
    <navPoint id="p1" playOrder="1"><navLabel><text>Chapter</text></navLabel><content src="ch.xhtml"/>
      <navPoint id="p2" playOrder="2"><navLabel><text>Part 2</text></navLabel><content src="ch.xhtml#s2"/></navPoint>
    </navPoint>
  </navMap>
</ncx>"""
    epub = _write_epub(tmp_path / "b.epub", {
        "OEBPS/content.opf": _opf(
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
            '<item id="ch" href="ch.xhtml" media-type="application/xhtml+xml"/>',
            '<itemref idref="ch"/>',
        ),
        "OEBPS/toc.ncx": ncx,
        "OEBPS/ch.xhtml": '<html><body><p>Lead.</p><h2 id="s2">Two</h2><p>Body two.</p></body></html>',
    })
    book = parse_epub(epub).book
    titled = {s["title"]: s for s in _walk(book["sections"]) if s.get("title")}
    assert [p["text"] for p in titled["Chapter"]["passages"]] == ["Lead."]
    assert [p["text"] for p in titled["Part 2"]["passages"]] == ["Two", "Body two."]
