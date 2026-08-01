"""TTSEngine interface — not implemented. Wired into pipeline.py as a clean
not-configured error so a real engine drops in later without touching the
epub parser. See ingestion.md's "TTS interface" section for the design.
"""

from typing import Protocol

from .types import SynthesisRequest, SynthesisResult


class TTSEngine(Protocol):
    def synthesize(self, request: SynthesisRequest) -> SynthesisResult: ...


def get_engine() -> TTSEngine:
    raise NotImplementedError(
        "No TTS engine configured yet. Narration is a deliberately deferred extension — "
        "see ingestion.md. `ingestion narrate <slug>` has nothing to call into until an "
        "engine (e.g. Coqui XTTS, Piper, ElevenLabs) is registered here."
    )
