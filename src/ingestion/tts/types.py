"""Request/result shapes for narration. Pydantic here is fine — these are internal
control-flow types within this module, not part of the cross-language BookDocument
contract (that one validates against schema/book-document.schema.json instead).
"""

from pydantic import BaseModel


class NarratorVoice(BaseModel):
    id: str
    name: str
    engine: str  # e.g. "coqui-xtts", "elevenlabs", "piper"
    voice_ref: str  # engine-specific voice id / model path


class SynthesisRequest(BaseModel):
    book_id: str
    chapter_id: str
    chapter_title: str
    passages: list[dict]  # [{id, text}, ...] — enough for any engine to synthesize from
    voice: NarratorVoice


class WordTiming(BaseModel):
    passage_id: str
    text: str
    start_ms: int
    end_ms: int


class SynthesisResult(BaseModel):
    narrator_id: str
    audio_path: str  # written by output.py; local path today, storage key later
    duration_ms: int
    words: list[WordTiming]  # forced-alignment output, passage_id-tagged — this is what
    # lets the Reader eventually resume playback mid-chapter (reader-issues #2) instead of
    # restarting from passage 0, since WordTiming.passage_id maps directly onto
    # ChapterAudioSchema.words[].passageId in the BookDocument schema.
