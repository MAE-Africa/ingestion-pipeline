#!/usr/bin/env python
"""Parity harness: legacy (pandoc) pipeline vs the v2 epubparser, run over
every EPUB in documents/done/ (or paths given as arguments), no network —
legacy asset uploads are stubbed out.

Reports per book: passage totals, uniqueness ratio (duplicated content in
the legacy output shows up here), passage-type histograms, section/spine
counts, notes, and table caption/header coverage.
"""

from __future__ import annotations

import collections
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))

from ingestion import output  # noqa: E402
from ingestion import pipeline  # noqa: E402
from ingestion.epubparser import parse_epub  # noqa: E402

# Legacy uploads assets mid-parse; stub the seam so it runs offline.
output.write_cover = lambda slug, data, ext: f"stub://covers/{slug}{ext}"
output.write_chapter_image = lambda slug, filename, data: f"stub://images/{slug}/{filename}"


def _walk(sections):
    for s in sections:
        yield s
        yield from _walk(s.get("children", []))


def summarize(book: dict) -> dict:
    sections = list(_walk(book["sections"]))
    passages = [p for s in sections for p in s["passages"]]
    texts = [p["text"] for p in passages if p["text"]]
    tables = [p["table"] for p in passages if p.get("table")]
    return {
        "sections": len(sections),
        "spine": len(book["spine"]),
        "passages": len(passages),
        "unique_texts": len(set(texts)),
        "types": dict(collections.Counter(p["type"] for p in passages)),
        "notes": len(book.get("notes", [])),
        "tables": len(tables),
        "tables_with_caption": sum(1 for t in tables if t.get("caption")),
        "tables_with_header": sum(1 for t in tables if t.get("header")),
        "titles": [s.get("title") for s in sections if s.get("title")][:6],
    }


def main(paths: list[str]) -> int:
    if not paths:
        paths = sorted(str(p) for p in (_REPO / "documents" / "done").glob("*.epub"))
    for path in paths:
        name = Path(path).name
        print(f"=== {name}")
        try:
            legacy = summarize(pipeline.ingest_epub(path))
        except Exception as err:
            legacy = {"error": f"{type(err).__name__}: {err}"}
        try:
            v2 = summarize(parse_epub(path).book)
        except Exception as err:
            v2 = {"error": f"{type(err).__name__}: {err}"}
        keys = sorted(set(legacy) | set(v2))
        for key in keys:
            a, b = legacy.get(key), v2.get(key)
            flag = "  " if a == b else "->"
            print(f"  {flag} {key:20s} legacy={a}  v2={b}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
