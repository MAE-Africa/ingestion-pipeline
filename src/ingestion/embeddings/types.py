"""Request/result shapes for semantic search embeddings. Internal to this module —
not part of the cross-language BookDocument contract.
"""

from pydantic import BaseModel


class Chunk(BaseModel):
    id: str  # f"{book_id}:{chapter_id}:{passage_ids[0]}-{passage_ids[-1]}"
    book_id: str
    chapter_id: str
    passage_ids: list[str]  # passages this chunk spans, in order
    text: str  # concatenated text fed to the embedding model


class EmbeddingResult(BaseModel):
    chunk_id: str
    model: str
    vector: list[float]
