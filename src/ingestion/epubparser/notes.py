"""Resolves harvested note bodies against citing marks.

Targets are **file-scoped** `(path, fragment)` pairs end to end — two files
can each contain `id="n1"` without colliding, which the legacy global-id
namespace could not guarantee. Notes are numbered in spine reading order,
so `note-1` is the first note a reader actually meets.

An ordinary internal link whose target turns out to be a harvested note
body is upgraded to a note mark (books that never label their references
with epub:type="noteref" still get working footnotes); a labeled note mark
whose target was never harvested is dropped rather than shipped dangling.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .content import FileContent, Mark, Passage

_BODY_MARKER = re.compile(r"^\s*[\[\(]?(\d{1,4}|[*†‡§¶#]+|[ivxlc]{1,6})[\]\)\.:]?\s", re.IGNORECASE)


@dataclass
class Note:
    id: str
    section_id: str
    marker: str
    text: str


def _iter_mark_holders(passage: Passage):
    """(text, marks) pairs for a passage — its own body plus every table
    cell, so note references inside tables resolve like any other."""
    yield passage.text, passage.marks
    if passage.table:
        for group in ("header", "rows", "footer"):
            for row in passage.table.get(group, []):
                for cell in row:
                    if cell.get("marks"):
                        yield cell["text"], cell["marks"]


def _marker_from_body(body: str) -> str | None:
    m = _BODY_MARKER.match(body)
    return m.group(1) if m else None


def _clean_note_body(body: str, marker: str) -> str:
    """Note text without its own leading marker (the reader renders the
    marker separately) and without NBSP padding runs."""
    text = body.replace("\xa0", " ")
    if marker:
        lead = re.match(
            r"^\s*[\[\(]?" + re.escape(marker) + r"[\]\)]?[.):\]]?\s+", text, re.IGNORECASE
        )
        if lead:
            text = text[lead.end():]
    return " ".join(text.split())


def resolve_notes(
    sections: list[tuple[str, list[Passage]]],
    files: dict[str, FileContent],
) -> list[Note]:
    """`sections` in spine reading order: (section_id, passages). Mutates
    marks in place (sets note_id, upgrades links, drops dangling notes) and
    returns the ordered note list."""
    notes: list[Note] = []
    note_id_by_target: dict[tuple[str, str], str] = {}

    def body_for(target: tuple[str, str | None]) -> str | None:
        path, fragment = target
        if not fragment:
            return None
        file = files.get(path)
        return file.notes.get(fragment) if file else None

    for section_id, passages in sections:
        for passage in passages:
            for text, marks in _iter_mark_holders(passage):
                kept: list[Mark] = []
                for mark in marks:
                    target = mark.note_target
                    if mark.kind == "link" and mark.link_target:
                        if body_for(mark.link_target) is not None:
                            target = mark.link_target
                    if target is None:
                        kept.append(mark)
                        continue
                    body = body_for(target)
                    if body is None:
                        if mark.kind == "note":
                            continue  # dangling labeled reference — drop
                        kept.append(mark)
                        continue
                    key = (target[0], target[1] or "")
                    note_id = note_id_by_target.get(key)
                    if note_id is None:
                        note_id = f"note-{len(notes) + 1}"
                        marker = text[mark.start:mark.end].strip() or _marker_from_body(body) or "*"
                        notes.append(
                            Note(
                                id=note_id,
                                section_id=section_id,
                                marker=marker,
                                text=_clean_note_body(body, marker),
                            )
                        )
                        note_id_by_target[key] = note_id
                    mark.kind = "note"
                    mark.note_id = note_id
                    mark.link_target = None
                    mark.href = None
                    kept.append(mark)
                marks[:] = kept
    return notes
