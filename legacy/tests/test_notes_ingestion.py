from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ingestion import output
from ingestion.pipeline import ingest_epub

_TRAVELLERS = Path(__file__).resolve().parents[1] / "documents" / "pending" / "Travellers of the World Revolution.epub"


@pytest.mark.skipif(not _TRAVELLERS.exists(), reason="fixture EPUB not present in documents/pending/")
def test_travellers_notes_do_not_blow_up_book_json(monkeypatch):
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

    book = ingest_epub(str(_TRAVELLERS))
    blob = (json.dumps(book, ensure_ascii=False) + "\n").encode("utf-8")

    assert len(blob) < 10_000_000
    assert max(len(note["text"]) for note in book["notes"]) < 5_000
    assert len(book["notes"]) == 1_300
