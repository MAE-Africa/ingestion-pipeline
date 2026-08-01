"""Naive chunking stub: one chunk per passage. Real chunking strategy (merging short
passages, token-aware splits) is deferred — this exists so pipeline.py and the
Chunk/EmbeddingResult shapes are already correct when a real strategy replaces it.
"""

from typing import Any

from .types import Chunk


def chunk_book(book: dict[str, Any]) -> list[Chunk]:
    chunks: list[Chunk] = []
    for chapter in book["chapters"]:
        for passage in chapter["passages"]:
            if not passage["text"]:
                continue
            chunks.append(
                Chunk(
                    id=f"{book['id']}:{chapter['id']}:{passage['id']}-{passage['id']}",
                    book_id=book["id"],
                    chapter_id=chapter["id"],
                    passage_ids=[passage["id"]],
                    text=passage["text"],
                )
            )
    return chunks
