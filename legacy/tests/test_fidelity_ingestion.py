from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ingestion import output
from ingestion.epub.passages import extract_passages
from ingestion.pipeline import _SectionBuild, _normalize_internal_links, ingest_epub
from ingestion.epub.passages import ExtractedPassage, Mark


def test_preserves_external_and_internal_links():
    extracted = extract_passages(
        b'<p>Read <a href="https://example.com">this</a> and <a href="chapter.xhtml#two">section 2.6</a>.</p>',
        "OPS/text/",
    )

    passage = extracted.passages[0]
    assert passage.text == "Read this and section 2.6."
    assert [(m.kind, m.href) for m in passage.marks] == [
        ("link", "https://example.com"),
        ("link", "OPS/text/chapter.xhtml#two"),
    ]


def test_normalizes_internal_links_to_reader_section_targets():
    passage = ExtractedPassage(
        type="paragraph",
        text="Go",
        marks=[
            Mark(0, 2, "link", href="OPS/text/next.xhtml#part-2"),
            Mark(0, 2, "link", href="https://example.com"),
            Mark(0, 2, "link", href="OPS/text/missing.xhtml#x"),
        ],
    )
    current = _SectionBuild("sec-1", "OPS/text/current.xhtml", None, "body", [passage])
    target = _SectionBuild("sec-2", "OPS/text/next.xhtml", None, "body", [])

    _normalize_internal_links([current, target])

    internal, external, unresolved = passage.marks
    assert (internal.href, internal.internal, internal.section_id, internal.fragment_id) == (None, True, "sec-2", "part-2")
    assert external.href == "https://example.com"
    assert (unresolved.href, unresolved.internal, unresolved.section_id, unresolved.fragment_id) == (
        "OPS/text/missing.xhtml#x", True, None, "x"
    )


def test_preserves_explicit_paragraph_alignment():
    extracted = extract_passages(b'<p style="text-align: center">A centered subhead</p>')

    assert extracted.passages[0].align == "center"


def test_preserves_list_nesting_code_and_rules():
    extracted = extract_passages(
        b'<ol start="3"><li><p>Third</p><ul><li><p>Nested</p></li></ul></li></ol>'
        b'<pre><code class="language-python">print(1)</code></pre><hr/>',
    )

    assert [(p.type, p.text, p.list_level, p.list_style, p.list_start) for p in extracted.passages[:2]] == [
        ("listItem", "Third", 1, "ordered", 3),
        ("listItem", "Nested", 2, "unordered", None),
    ]
    assert extracted.passages[2].type == "code"
    assert extracted.passages[2].language == "python"
    assert extracted.passages[3].type == "horizontalRule"


def test_preserves_tables_and_definition_lists():
    extracted = extract_passages(
        b'<table><caption>Data</caption><thead><tr><th>Name</th><th>Value</th></tr></thead>'
        b'<tbody><tr><td>A</td><td>1</td></tr></tbody></table>'
        b'<dl><dt>Term</dt><dd>Meaning</dd></dl>'
    )

    table, definitions = extracted.passages
    assert table.table == {
        "caption": "Data",
        "header": [[{"text": "Name"}, {"text": "Value"}]],
        "rows": [[{"text": "A"}, {"text": "1"}]],
    }
    assert definitions.definitions == [{"term": "Term", "definitions": ["Meaning"]}]


def test_opf_cover_is_attached_to_cover_reading_section(monkeypatch):
    monkeypatch.setattr(
        output,
        "write_chapter_image",
        lambda slug, filename, image_bytes: f"https://example.com/images/{slug}/{filename}",
    )
    monkeypatch.setattr(
        output,
        "write_cover",
        lambda slug, image_bytes, ext: f"https://example.com/covers/{slug}{ext}",
    )

    epub_path = Path(__file__).resolve().parents[1] / "documents" / "done" / "Black Reconstruction in America.epub"
    book = ingest_epub(str(epub_path))

    assert book["metadata"]["cover"]
    assert book["sections"][0]["kind"] == "front"
    assert book["sections"][0]["passages"][0]["src"] == book["metadata"]["cover"]
