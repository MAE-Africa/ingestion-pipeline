"""Table extraction fidelity.

The stray-anchor and header/caption cases mirror real Calibre-converted
EPUBs (Kicking Away the Ladder's Tables 3.1-3.5), where invalid `<a
id="filepos...">` anchors between rows made pandoc abandon the whole table
and no table carried its `<thead>` or `<caption>` in actual markup.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ingestion.epub.passages import extract_passages


def _tables(passages):
    return [p for p in passages if p.type == "table"]


def test_survives_stray_anchors_between_rows():
    # Anchors directly inside <table>/<tr> (invalid content a browser would
    # foster-parent out) previously made pandoc drop the table entirely.
    extracted = extract_passages(
        b"<table>"
        b"<tr><td>Australia</td><td>1903</td></tr>"
        b'<a id="filepos1"></a>'
        b"<tr><td>France</td><td>1946</td></tr>"
        b'<a id="filepos2"></a>'
        b"</table>"
    )

    tables = _tables(extracted.passages)
    assert len(tables) == 1
    rows = tables[0].table["rows"]
    assert [[c["text"] for c in row] for row in rows] == [
        ["Australia", "1903"],
        ["France", "1946"],
    ]


def test_promotes_all_bold_first_row_to_header():
    extracted = extract_passages(
        b"<table>"
        b"<tr><td/><td><b>Health</b></td><td><i><b>Pension</b></i></td></tr>"
        b"<tr><td>Germany</td><td>1883</td><td>1889</td></tr>"
        b"</table>"
    )

    table = _tables(extracted.passages)[0].table
    assert [c["text"] for c in table["header"][0]] == ["", "Health", "Pension"]
    assert [c["text"] for c in table["rows"][0]] == ["Germany", "1883", "1889"]


def test_does_not_promote_ordinary_first_row():
    extracted = extract_passages(
        b"<table>"
        b"<tr><td>Sweden</td><td>1688</td></tr>"
        b"<tr><td>UK</td><td>1694</td></tr>"
        b"</table>"
    )

    table = _tables(extracted.passages)[0].table
    assert "header" not in table
    assert len(table["rows"]) == 2


def test_absorbs_preceding_label_and_title_paragraphs_as_caption():
    extracted = extract_passages(
        b"<p>Prose before.</p>"
        b"<p><b>Table 3.1</b></p>"
        b"<p>Introduction of Democracy in the NDCs</p>"
        b"<table><tr><td>Australia</td><td>1903</td></tr></table>"
    )

    assert [p.type for p in extracted.passages] == ["paragraph", "table"]
    assert extracted.passages[0].text == "Prose before."
    table = extracted.passages[1].table
    assert table["caption"] == "Table 3.1. Introduction of Democracy in the NDCs"


def test_absorbs_single_labeled_caption_paragraph():
    extracted = extract_passages(
        b"<p>Table 2: Income per capita</p>"
        b"<table><tr><td>A</td></tr><tr><td>B</td></tr></table>"
    )

    assert [p.type for p in extracted.passages] == ["table"]
    assert extracted.passages[0].table["caption"] == "Table 2: Income per capita"


def test_leaves_unrelated_preceding_paragraph_alone():
    extracted = extract_passages(
        b"<p>The data shows a clear pattern of late adoption.</p>"
        b"<table><tr><td>A</td></tr><tr><td>B</td></tr></table>"
    )

    assert [p.type for p in extracted.passages] == ["paragraph", "table"]
    assert "caption" not in extracted.passages[1].table


def test_normalizes_nbsp_padding_in_cells():
    extracted = extract_passages(
        "<table><tr><td>\xa0\xa0\xa0Country\xa0</td><td>Universal\xa0Suffrage</td></tr>"
        "<tr><td>X</td><td>Y</td></tr></table>".encode("utf-8")
    )

    rows = _tables(extracted.passages)[0].table["rows"]
    assert [c["text"] for c in rows[0]] == ["Country", "Universal Suffrage"]


def test_presentation_role_table_flattens_to_normal_passages():
    extracted = extract_passages(
        b'<table role="presentation">'
        b"<tr><td><p>First block of prose.</p></td></tr>"
        b"<tr><td><p>Second block of prose.</p></td></tr>"
        b"</table>"
    )

    assert _tables(extracted.passages) == []
    assert [p.text for p in extracted.passages] == [
        "First block of prose.",
        "Second block of prose.",
    ]


def test_table_nested_in_blockquote_is_not_dropped():
    extracted = extract_passages(
        b"<blockquote><p>As the report put it:</p>"
        b"<table><tr><td>Year</td><td>1900</td></tr></table>"
        b"</blockquote>"
    )

    kinds = [p.type for p in extracted.passages]
    assert kinds == ["blockquote", "table"]
    assert extracted.passages[1].table["rows"][0][0]["text"] == "Year"


def test_table_passage_text_includes_caption_and_header():
    extracted = extract_passages(
        b"<table><caption>Growth rates</caption>"
        b"<thead><tr><th>Country</th><th>Rate</th></tr></thead>"
        b"<tbody><tr><td>Korea</td><td>7%</td></tr></tbody>"
        b"</table>"
    )

    passage = _tables(extracted.passages)[0]
    assert passage.table["caption"] == "Growth rates"
    for expected in ("Growth rates", "Country", "Korea"):
        assert expected in passage.text


def test_css_class_emphasis_promotes_header_and_prose_marks():
    from ingestion.epub.styles import StyleClasses

    styles = StyleClasses()
    styles.update_from_css(
        ".bold { font-weight: bold; } .calibre2, span.italic { font-style: italic }"
    )
    assert styles.bold == {"bold"}
    assert styles.italic == {"calibre2", "italic"}

    extracted = extract_passages(
        b"<p>Plain and <span class=\"calibre2\">slanted</span> words.</p>"
        b"<table>"
        b"<tr><td><span class=\"italic\"><span class=\"bold\">Country</span></span></td>"
        b"<td><span class=\"bold\">Year</span></td></tr>"
        b"<tr><td>Australia</td><td>1903</td></tr>"
        b"</table>",
        style_classes=styles,
    )

    prose = extracted.passages[0]
    assert [(m.kind, prose.text[m.start:m.end]) for m in prose.marks] == [("em", "slanted")]

    table = _tables(extracted.passages)[0].table
    assert [c["text"] for c in table["header"][0]] == ["Country", "Year"]
    assert [c["text"] for c in table["rows"][0]] == ["Australia", "1903"]


def test_inline_chapter_style_block_is_honored():
    from ingestion.epub.styles import StyleClasses

    extracted = extract_passages(
        b"<style>.special { font-style: italic }</style>"
        b'<p>An <span class="special">inline-styled</span> word.</p>',
        style_classes=StyleClasses(),
    )

    p = extracted.passages[0]
    assert [(m.kind, p.text[m.start:m.end]) for m in p.marks] == [("em", "inline-styled")]
