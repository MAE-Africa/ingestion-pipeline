"""Resolves footnote/endnote references collected during passage extraction
into stable Note records, and rewrites each passage's pending `note` marks
in place. Two-phase because a note's body can live in a different spine file
than its reference (a separate end-of-book notes section, or per-section
footnote files) — passages.py can only harvest raw bodies and record raw
hrefs as it walks each file independently; this module reconciles the two
once every section in the book has been extracted.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass

from .passages import ExtractedPassage, Mark


@dataclass
class Note:
    id: str
    section_id: str
    marker: str
    text: str


def _target_id(href: str) -> str:
    """A note_ref is a raw href, e.g. "notes.xhtml#fn12" or "#fn12" — the bare
    fragment id is what raw_notes (harvested by `id` attribute) is keyed on.
    """
    return href.split("#", 1)[1] if "#" in href else posixpath.basename(href)


def resolve_notes(
    section_passages: list[tuple[str, list[ExtractedPassage]]],
    raw_notes: dict[str, str],
) -> list[Note]:
    notes: list[Note] = []
    note_id_by_target: dict[str, str] = {}

    # Pass 1: for every pending note-ref mark, resolve its target id and
    # materialize a Note record — skip refs whose body was never found. A
    # plain Link becomes a note only when its destination was positively
    # harvested as a note body. This preserves ordinary short fragment links.
    for section_id, passages in section_passages:
        for passage in passages:
            for mark in passage.marks:
                href = mark.note_ref if mark.kind == "note" else mark.href if mark.kind == "link" else None
                if not href:
                    continue
                target_id = _target_id(href)
                if target_id not in raw_notes or target_id in note_id_by_target:
                    continue
                note_id = f"note-{len(notes) + 1}"
                note_id_by_target[target_id] = note_id
                notes.append(
                    Note(
                        id=note_id,
                        section_id=section_id,
                        marker=passage.text[mark.start : mark.end],
                        text=raw_notes[target_id],
                    )
                )

    # Pass 2: rewrite marks in place. Past this point, a "note" mark's
    # note_ref field holds the resolved Note.id, not a raw href — pipeline.py
    # writes it out as Mark.noteId when serializing. Explicit note markers
    # whose target body was never found are dropped; normal links survive.
    for _section_id, passages in section_passages:
        for passage in passages:
            kept: list[Mark] = []
            for mark in passage.marks:
                if mark.kind not in ("note", "link"):
                    kept.append(mark)
                    continue
                href = mark.note_ref if mark.kind == "note" else mark.href
                target_id = _target_id(href) if href else None
                resolved = note_id_by_target.get(target_id) if target_id else None
                if resolved:
                    kept.append(Mark(start=mark.start, end=mark.end, kind="note", note_ref=resolved))
                elif mark.kind == "link":
                    kept.append(mark)
            passage.marks = kept

    return notes
