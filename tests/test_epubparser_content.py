"""Content-walker fidelity for the v2 parser (epubparser.content).

Ports the rules pinned against the legacy extractor — tables, marks,
alignment, lists — plus the v2-only behaviors (anchor maps, marks inside
table cells, CSS-class emphasis).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ingestion.epubparser.content import extract_file
from ingestion.epubparser.css import StyleClasses


def _tables(passages):
    return [p for p in passages if p.type == "table"]


def test_survives_stray_anchors_between_rows():
    fc = extract_file(
        b"<table>"
        b"<tr><td>Australia</td><td>1903</td></tr>"
        b'<a id="filepos1"></a>'
        b"<tr><td>France</td><td>1946</td></tr>"
        b"</table>",
        "ch.xhtml",
    )
    tables = _tables(fc.passages)
    assert len(tables) == 1
    assert [[c["text"] for c in row] for row in tables[0].table["rows"]] == [
        ["Australia", "1903"],
        ["France", "1946"],
    ]
    assert "filepos1" in fc.anchors


def test_promotes_all_bold_first_row_to_header():
    fc = extract_file(
        b"<table>"
        b"<tr><td/><td><b>Health</b></td><td><i><b>Pension</b></i></td></tr>"
        b"<tr><td>Germany</td><td>1883</td><td>1889</td></tr>"
        b"</table>",
        "ch.xhtml",
    )
    table = _tables(fc.passages)[0].table
    assert [c["text"] for c in table["header"][0]] == ["", "Health", "Pension"]
    assert [c["text"] for c in table["rows"][0]] == ["Germany", "1883", "1889"]


def test_does_not_promote_ordinary_first_row():
    fc = extract_file(
        b"<table><tr><td>Sweden</td><td>1688</td></tr><tr><td>UK</td><td>1694</td></tr></table>",
        "ch.xhtml",
    )
    assert "header" not in _tables(fc.passages)[0].table


def test_thead_and_th_rows_become_header():
    fc = extract_file(
        b"<table><thead><tr><th>Country</th><th>Rate</th></tr></thead>"
        b"<tbody><tr><td>Korea</td><td>7%</td></tr></tbody></table>",
        "ch.xhtml",
    )
    table = _tables(fc.passages)[0].table
    assert [c["text"] for c in table["header"][0]] == ["Country", "Rate"]
    assert len(table["rows"]) == 1


def test_absorbs_preceding_label_and_title_paragraphs_as_caption():
    fc = extract_file(
        b"<p>Prose before.</p>"
        b"<p><b>Table 3.1</b></p>"
        b"<p>Introduction of Democracy in the NDCs</p>"
        b"<table><tr><td>A</td><td>B</td></tr></table>",
        "ch.xhtml",
    )
    assert [p.type for p in fc.passages] == ["paragraph", "table"]
    assert fc.passages[1].table["caption"] == "Table 3.1. Introduction of Democracy in the NDCs"


def test_leaves_unrelated_preceding_paragraph_alone():
    fc = extract_file(
        b"<p>The data shows a clear pattern.</p><table><tr><td>A</td></tr><tr><td>B</td></tr></table>",
        "ch.xhtml",
    )
    assert [p.type for p in fc.passages] == ["paragraph", "table"]
    assert "caption" not in fc.passages[1].table


def test_normalizes_nbsp_padding_in_cells():
    fc = extract_file(
        "<table><tr><td>\xa0\xa0\xa0Country\xa0</td><td>X</td></tr><tr><td>A</td><td>B</td></tr></table>".encode(),
        "ch.xhtml",
    )
    assert _tables(fc.passages)[0].table["rows"][0][0]["text"] == "Country"


def test_presentation_role_table_flattens():
    fc = extract_file(
        b'<table role="presentation"><tr><td><p>First prose.</p></td></tr>'
        b"<tr><td><p>Second prose.</p></td></tr></table>",
        "ch.xhtml",
    )
    assert _tables(fc.passages) == []
    assert [p.text for p in fc.passages] == ["First prose.", "Second prose."]


def test_marks_inside_table_cells_survive():
    fc = extract_file(
        b"<table><tr><td>Plain</td><td>See <i>Capital</i><sup><a href=\"n.xhtml#n1\">1</a></sup></td></tr>"
        b"<tr><td>x</td><td>y</td></tr></table>",
        "text/ch.xhtml",
    )
    cell = _tables(fc.passages)[0].table["rows"][0][1]
    kinds = {m.kind for m in cell["marks"]}
    assert "em" in kinds and "note" in kinds
    note = next(m for m in cell["marks"] if m.kind == "note")
    assert note.note_target == ("text/n.xhtml", "n1")


def test_inline_marks_links_and_alignment():
    fc = extract_file(
        b'<p style="text-align: center">Read <a href="https://x.com">this</a> and <i>that</i>.</p>',
        "ch.xhtml",
    )
    p = fc.passages[0]
    assert p.align == "center"
    assert [(m.kind, p.text[m.start:m.end]) for m in p.marks] == [
        ("link", "this"),
        ("em", "that"),
    ]


def test_css_class_emphasis():
    styles = StyleClasses()
    styles.update_from_css(".calibre2 { font-style: italic } .bold { font-weight: bold }")
    fc = extract_file(
        b'<p>Plain <span class="calibre2">slanted</span> <span class="bold">heavy</span></p>',
        "ch.xhtml",
        styles,
    )
    p = fc.passages[0]
    assert [(m.kind, p.text[m.start:m.end]) for m in p.marks] == [
        ("em", "slanted"),
        ("strong", "heavy"),
    ]


def test_inline_style_block_emphasis():
    fc = extract_file(
        b"<style>.sp { font-style: italic }</style>"
        b'<p>An <span class="sp">inline</span> word.</p>',
        "ch.xhtml",
        StyleClasses(),
    )
    p = fc.passages[0]
    assert [(m.kind, p.text[m.start:m.end]) for m in p.marks] == [("em", "inline")]


def test_lists_nesting_start_and_bare_items():
    fc = extract_file(
        b'<ol start="3"><li><p>Third</p><ul><li>Bare nested</li></ul></li></ol>',
        "ch.xhtml",
    )
    assert [(p.type, p.list_style, p.list_level, p.list_start) for p in fc.passages] == [
        ("listItem", "ordered", 1, 3),
        ("listItem", "unordered", 2, None),
    ]


def test_code_rule_and_headings():
    fc = extract_file(
        b'<h2>Title</h2><pre><code class="language-python">print(1)</code></pre><hr/>',
        "ch.xhtml",
    )
    assert [(p.type, p.level, p.language) for p in fc.passages] == [
        ("heading", 2, None),
        ("code", None, "python"),
        ("horizontalRule", None, None),
    ]


def test_note_body_harvested_out_of_flow():
    fc = extract_file(
        b'<p>Text<sup><a epub:type="noteref" href="#fn1">1</a></sup>.</p>'
        b'<aside epub:type="footnote" id="fn1"><p>The footnote body.</p></aside>',
        "ch.xhtml",
    )
    assert [p.type for p in fc.passages] == ["paragraph"]
    assert fc.notes == {"fn1": "The footnote body."}
    note_mark = fc.passages[0].marks[0]
    assert note_mark.kind == "note" and note_mark.note_target == ("ch.xhtml", "fn1")


def test_anchor_map_tracks_headings_and_paragraphs():
    fc = extract_file(
        b'<p id="a">One</p><h2 id="b">Two</h2><p>Three</p><p id="c">Four</p>',
        "ch.xhtml",
    )
    assert fc.anchors == {"a": 0, "b": 1, "c": 3}


def test_svg_wrapped_cover_image():
    fc = extract_file(
        b'<div><svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
        b'<image xlink:href="cover.jpeg" width="600" height="800"/></svg></div>',
        "titlepage.xhtml",
    )
    assert [p.type for p in fc.passages] == ["image"]
    assert fc.passages[0].src == "cover.jpeg"


def test_pagebreak_markers_do_not_leak_text():
    fc = extract_file(
        b'<p>Before <span epub:type="pagebreak" id="pg9" title="9">9</span> after.</p>',
        "ch.xhtml",
    )
    assert fc.passages[0].text == "Before after."
    assert "pg9" in fc.anchors
