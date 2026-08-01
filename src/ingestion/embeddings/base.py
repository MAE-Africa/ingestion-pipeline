"""EmbeddingEngine interface — not implemented. Same seam pattern as tts/base.py.
See ingestion.md's "Embedding interface" section.
"""

from typing import Protocol

from .types import Chunk, EmbeddingResult


class EmbeddingEngine(Protocol):
    def embed(self, chunks: list[Chunk]) -> list[EmbeddingResult]: ...


def get_engine() -> EmbeddingEngine:
    raise NotImplementedError(
        "No embedding engine configured yet — see ingestion.md. `ingestion embed <slug>` "
        "has nothing to call into until a model (local sentence-transformers or hosted) "
        "is registered here."
    )
