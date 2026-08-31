"""Assembles parsed files into a BookDocument.

The core fix over the legacy pipeline: each spine file is parsed **exactly
once**, and TOC entries claim non-overlapping *slices* of its passages via
their fragment anchors — sub-heading entries split the file instead of
re-extracting it (which used to duplicate whole chapters 31x). Slice
boundaries: an entry claims from its anchor's passage to the next TOC
anchor in the same file; the file's first entry always starts at 0 so
lead-in content is never lost; duplicate targets yield titled, passage-less
nav sections rather than ghosts or copies.
"""

from __future__ import annotations

import re
import unicodedata
import zipfile
from dataclasses import dataclass, field

from .. import validate
from .content import FileContent, Mark, Passage, extract_file
from .css import StyleClasses, collect_styles
from .notes import Note, resolve_notes
from .package import PackageDoc, parse_package
from .toc import TocEntry, classify_kind, parse_kinds, parse_toc

_COMBINING = re.compile(r"[̀-ͯ]")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_CONTENT_MIMES = ("application/xhtml+xml", "text/html")


def slugify(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    stripped = _COMBINING.sub("", normalized).lower()
    return _NON_ALNUM.sub("-", stripped).strip("-")


@dataclass
class _Section:
    id: str
    title: str | None
    kind: str
    path: str | None = None
    start: int = 0
    end: int = 0
    children: list["_Section"] = field(default_factory=list)

    def passages(self, files: dict[str, FileContent]) -> list[Passage]:
        if self.path is None or self.end <= self.start:
            return []
        return files[self.path].passages[self.start:self.end]


@dataclass
class ParsedBook:
    book: dict
    image_paths: list[str]  # zip-internal paths of body images, in reading order
    cover_path: str | None  # zip-internal path of the cover asset


class _Assembler:
    def __init__(self, zip_file: zipfile.ZipFile, pkg: PackageDoc) -> None:
        self.zip = zip_file
        self.pkg = pkg
        self.files: dict[str, FileContent] = {}
        self.file_order: dict[str, int] = {}
        self.counter = 0

    def next_id(self) -> str:
        self.counter += 1
        return f"sec-{self.counter}"

    def extract(self, styles: StyleClasses, toc_paths: set[str]) -> None:
        paths = [item.path for item in self.pkg.spine_content()]
        for item in self.pkg.spine_content(include_nonlinear=True):
            if item.path not in paths and item.path in toc_paths:
                paths.append(item.path)
        for path in toc_paths:
            item = self.pkg.by_path.get(path)
            if item is not None and item.media_type in _CONTENT_MIMES and path not in paths:
                paths.append(path)
        for path in paths:
            try:
                data = self.zip.read(path)
            except KeyError:
                continue
            self.file_order[path] = len(self.file_order)
            self.files[path] = extract_file(data, path, styles)
        # Note references may target files outside the reading order (e.g. a
        # linear="no" notes sidecar) — extract those too, for bodies only.
        targets: set[str] = set()
        for content in self.files.values():
            for passage in content.passages:
                for _text, marks in _mark_holders(passage):
                    for mark in marks:
                        for target in (mark.note_target, mark.link_target):
                            if target and target[0] not in self.files:
                                targets.add(target[0])
        for path in targets:
            item = self.pkg.by_path.get(path)
            if item is None or item.media_type not in _CONTENT_MIMES:
                continue
            try:
                data = self.zip.read(path)
            except KeyError:
                continue
            self.file_order.setdefault(path, len(self.file_order))
            self.files[path] = extract_file(data, path, styles)


def _mark_holders(passage: Passage):
    yield passage.text, passage.marks
    if passage.table:
        for group in ("header", "rows", "footer"):
            for row in passage.table.get(group, []):
                for cell in row:
                    if cell.get("marks"):
                        yield cell["text"], cell["marks"]


def _merge_orphan_continuations(
    assembler: "_Assembler", claimed_paths: set[str], kinds: dict[str, str]
) -> None:
    """A spine file that no TOC entry (at any level, any fragment) ever
    addresses is usually not a distinct page at all: Calibre silently
    splits one big chapter file into several physical files at internal
    page breaks, and only the first piece keeps a nav entry — the rest
    would otherwise surface as untitled sibling sections instead of
    finishing the chapter they belong to. Fold such an orphan into
    whichever claimed file precedes it in reading order. An orphan the
    guide/landmarks *do* classify (a real colophon, an extra credits page)
    keeps its own section — that classification means it's a deliberate
    standalone page, not a page-break artifact."""
    owner_path: str | None = None
    for path in list(assembler.file_order):
        if path in claimed_paths:
            owner_path = path
            continue
        if owner_path is None or classify_kind(kinds.get(path)) != "unknown":
            continue
        owner = assembler.files[owner_path]
        orphan = assembler.files.pop(path)
        del assembler.file_order[path]
        offset = len(owner.passages)
        owner.passages.extend(orphan.passages)
        for anchor_id, idx in orphan.anchors.items():
            owner.anchors.setdefault(anchor_id, idx + offset)
        for note_id, text in orphan.notes.items():
            owner.notes.setdefault(note_id, text)
        _retarget_path(assembler.files.values(), path, owner_path)


def _retarget_path(contents, old_path: str, new_path: str) -> None:
    """Marks embedded anywhere in the book may cite `old_path` (a note or
    internal link into the file that just got merged away) — repoint them
    at the file that absorbed its content."""
    for content in contents:
        for passage in content.passages:
            for _text, marks in _mark_holders(passage):
                for mark in marks:
                    if mark.note_target and mark.note_target[0] == old_path:
                        mark.note_target = (new_path, mark.note_target[1])
                    if mark.link_target and mark.link_target[0] == old_path:
                        mark.link_target = (new_path, mark.link_target[1])


def _harvest_referenced_notes(files: dict[str, FileContent]) -> None:
    """Books without any note-body markup (no epub:type, no class hints)
    still cite notes via sup-wrapped links; the bodies are plain paragraphs
    ("1 Kindleberger (1996) ...") at a file's end. When a note-kind mark
    targets an anchor that wasn't harvested, and the anchored passage's text
    begins with the citing marker, that passage IS the note body: harvest it
    and remove it from the reading flow. Runs before slicing — removals
    remap every anchor index."""
    candidates: dict[str, dict[str, str]] = {}
    for content in files.values():
        for passage in content.passages:
            for text, marks in _mark_holders(passage):
                for mark in marks:
                    if mark.kind != "note" or not mark.note_target:
                        continue
                    path, fragment = mark.note_target
                    target_file = files.get(path)
                    if target_file is None or not fragment or fragment in target_file.notes:
                        continue
                    marker = text[mark.start:mark.end].strip()
                    if marker:
                        candidates.setdefault(path, {}).setdefault(fragment, marker)

    for path, fragments in candidates.items():
        content = files[path]
        remove: set[int] = set()
        for fragment, marker in fragments.items():
            index = content.anchors.get(fragment)
            if index is None or index >= len(content.passages) or index in remove:
                continue
            body = content.passages[index]
            if body.type not in ("paragraph", "blockquote", "listItem"):
                continue
            norm = marker.strip("[]().:").lower()
            if not norm or not body.text.lower().startswith(norm):
                continue
            rest = body.text[len(norm):]
            if rest[:1].isdigit():  # citing "1" must not claim "12 ..."
                continue
            content.notes[fragment] = body.text
            remove.add(index)
        if remove:
            _remove_passages(content, remove)


def _remove_passages(content: FileContent, remove: set[int]) -> None:
    removed_sorted = sorted(remove)
    content.passages = [p for i, p in enumerate(content.passages) if i not in remove]

    def shift(index: int) -> int:
        import bisect

        return index - bisect.bisect_right(removed_sorted, index - 1)

    content.anchors = {anchor_id: shift(idx) for anchor_id, idx in content.anchors.items()}


def _collect_paths(entries: list[TocEntry]) -> set[str]:
    paths: set[str] = set()
    for e in entries:
        if e.path:
            paths.add(e.path)
        paths |= _collect_paths(e.children)
    return paths


def _anchor_path(entry: TocEntry) -> str | None:
    if entry.path:
        return entry.path
    for child in entry.children:
        found = _anchor_path(child)
        if found:
            return found
    return None


def _compute_slices(
    entries: list[TocEntry], files: dict[str, FileContent]
) -> dict[int, tuple[int, int]]:
    """id(entry) -> (start, end) slice of its file's passages. Entries are
    visited in TOC order; per file, claims are sorted by anchor position,
    the first claim is extended to the top of the file, and later claims at
    the same position get empty slices (first one wins the content)."""
    claims_by_file: dict[str, list[tuple[int, TocEntry]]] = {}

    def visit(entry_list: list[TocEntry]) -> None:
        for entry in entry_list:
            if entry.path and entry.path in files:
                content = files[entry.path]
                if entry.fragment:
                    start = content.anchors.get(entry.fragment, len(content.passages))
                else:
                    start = 0
                claims_by_file.setdefault(entry.path, []).append((start, entry))
            visit(entry.children)

    visit(entries)

    slices: dict[int, tuple[int, int]] = {}
    for path, claims in claims_by_file.items():
        total = len(files[path].passages)
        claims.sort(key=lambda c: c[0])
        starts = [c[0] for c in claims]
        taken: set[int] = set()
        for i, (start, entry) in enumerate(claims):
            if start in taken:
                slices[id(entry)] = (start, start)  # duplicate target: nav-only
                continue
            taken.add(start)
            effective_start = 0 if not taken - {start} else start  # first claim owns the lead-in
            next_start = next((s for s in starts[i + 1:] if s > start), total)
            slices[id(entry)] = (effective_start, next_start)
    return slices


def _build_sections(
    assembler: _Assembler,
    entries: list[TocEntry],
    slices: dict[int, tuple[int, int]],
    kinds: dict[str, str],
) -> list[_Section]:
    sections: list[_Section] = []
    for entry in entries:
        start, end = slices.get(id(entry), (0, 0))
        section = _Section(
            id=assembler.next_id(),
            title=entry.title,
            kind=classify_kind(kinds.get(entry.path)) if entry.path else "unknown",
            path=entry.path if entry.path in assembler.files else None,
            start=start,
            end=end,
        )
        section.children = _build_sections(assembler, entry.children, slices, kinds)
        sections.append(section)
    return sections


def _prune_empty(sections: list[_Section]) -> list[_Section]:
    """Drops sections that carry nothing at all — no title, no passages, no
    surviving children (blank divider files, empty wrappers). A *titled*
    empty section survives: it is a legitimate nav label."""
    kept: list[_Section] = []
    for s in sections:
        s.children = _prune_empty(s.children)
        if s.title or s.children or s.end > s.start:
            kept.append(s)
    return kept


def _flatten(sections: list[_Section]) -> list[_Section]:
    out: list[_Section] = []
    for s in sections:
        out.append(s)
        out.extend(_flatten(s.children))
    return out


def _mark_to_dict(m: Mark) -> dict:
    d: dict = {"start": m.start, "end": m.end, "kind": m.kind}
    if m.kind == "note" and m.note_id:
        d["noteId"] = m.note_id
    if m.kind == "link":
        if m.href:
            d["href"] = m.href
        if m.internal:
            d["internal"] = True
        if m.section_id:
            d["sectionId"] = m.section_id
        if m.fragment_id:
            d["fragmentId"] = m.fragment_id
    return d


def _cell_to_dict(cell: dict) -> dict:
    d = {k: v for k, v in cell.items() if k != "marks"}
    if cell.get("marks"):
        d["marks"] = [_mark_to_dict(m) for m in cell["marks"]]
    return d


def _table_to_dict(table: dict) -> dict:
    d: dict = {"rows": [[_cell_to_dict(c) for c in row] for row in table["rows"]]}
    if table.get("caption"):
        d["caption"] = table["caption"]
    for group in ("header", "footer"):
        if table.get(group):
            d[group] = [[_cell_to_dict(c) for c in row] for row in table[group]]
    return d


def _passage_to_dict(p: Passage, passage_id: str, index: int) -> dict:
    d: dict = {"id": passage_id, "index": index, "type": p.type, "text": p.text}
    if p.level:
        d["level"] = p.level
    if p.marks:
        d["marks"] = [_mark_to_dict(m) for m in p.marks]
    if p.type == "image":
        if p.src:
            d["src"] = p.src
        if p.caption:
            d["caption"] = p.caption
    if p.align:
        d["align"] = p.align
    if p.list_level:
        d["listLevel"] = p.list_level
    if p.list_style:
        d["listStyle"] = p.list_style
    if p.list_start:
        d["listStart"] = p.list_start
    if p.language:
        d["language"] = p.language
    if p.table:
        d["table"] = _table_to_dict(p.table)
    if p.definitions:
        d["definitions"] = p.definitions
    return d


def _section_to_dict(s: _Section, files: dict[str, FileContent]) -> dict:
    d: dict = {
        "id": s.id,
        "kind": s.kind,
        "passages": [
            _passage_to_dict(p, f"{s.id}-p{j}", j) for j, p in enumerate(s.passages(files))
        ],
        "children": [_section_to_dict(c, files) for c in s.children],
    }
    if s.title:
        d["title"] = s.title
    return d


def _attach_cover(
    content_sections: list[_Section],
    files: dict[str, FileContent],
    kinds: dict[str, str],
    cover_path: str,
) -> str | None:
    """Ensure the guide/landmark-designated cover page shows the OPF-declared
    cover asset even when its markup uses a CSS/JS proxy no parser can see.
    Rewrites an existing image passage in place; when the cover page has no
    image at all, returns the section id so the serialized document can have
    one prepended (mutating the passage lists here would invalidate every
    anchor and slice index after the insertion point)."""
    cover_sections = [
        s for s in content_sections
        if s.path and "cover" in (kinds.get(s.path) or "").lower()
    ]
    if not cover_sections:
        cover_sections = [s for s in content_sections if s.kind == "front"][:1]
    if not cover_sections:
        return None
    section = cover_sections[0]
    image = next((p for p in section.passages(files) if p.type == "image"), None)
    if image is not None:
        image.src = cover_path
        return None
    return section.id


def _prepend_cover_passage(sections: list[dict], section_id: str, cover_path: str) -> None:
    for s in sections:
        if s["id"] == section_id:
            s["passages"].insert(0, {"type": "image", "text": "", "src": cover_path})
            for j, p in enumerate(s["passages"]):
                p["id"] = f"{section_id}-p{j}"
                p["index"] = j
            return
        _prepend_cover_passage(s["children"], section_id, cover_path)


def _resolve_internal_links(
    content_sections: list[_Section], files: dict[str, FileContent]
) -> None:
    by_file: dict[str, list[_Section]] = {}
    for s in content_sections:
        by_file.setdefault(s.path, []).append(s)
    for sections in by_file.values():
        sections.sort(key=lambda s: s.start)

    def owner(path: str, fragment: str | None) -> tuple[str | None, str | None]:
        sections = by_file.get(path)
        if not sections:
            return None, fragment
        content = files[path]
        index = content.anchors.get(fragment, 0) if fragment else 0
        chosen = sections[0]
        for s in sections:
            if s.start <= index:
                chosen = s
            else:
                break
        return chosen.id, fragment

    for section in content_sections:
        for passage in section.passages(files):
            for _text, marks in _mark_holders(passage):
                for mark in marks:
                    if mark.kind != "link" or not mark.link_target:
                        continue
                    path, fragment = mark.link_target
                    section_id, fragment = owner(path, fragment)
                    mark.internal = True
                    mark.fragment_id = fragment
                    if section_id:
                        mark.section_id = section_id
                        mark.href = None
                    else:
                        mark.href = f"{path}#{fragment}" if fragment else path


def _check_invariants(book: dict) -> None:
    def walk(sections):
        for s in sections:
            yield s
            yield from walk(s["children"])

    content_ids = [s["id"] for s in walk(book["sections"]) if s["passages"]]
    spine = book["spine"]
    if sorted(spine) != sorted(content_ids):
        raise ValueError(
            f"spine/sections mismatch: {len(spine)} spine ids vs {len(content_ids)} content sections"
        )
    note_ids = {n["id"] for n in book["notes"]}
    for s in walk(book["sections"]):
        for p in s["passages"]:
            for holder_text, marks in _dict_mark_holders(p):
                for m in marks:
                    if not (0 <= m["start"] <= m["end"] <= len(holder_text)):
                        raise ValueError(f"mark out of bounds in passage {p['id']}")
                    if m["kind"] == "note" and m.get("noteId") not in note_ids:
                        raise ValueError(f"unresolved note mark in passage {p['id']}")


def _dict_mark_holders(p: dict):
    yield p["text"], p.get("marks", [])
    table = p.get("table")
    if table:
        for group in ("header", "rows", "footer"):
            for row in table.get(group, []):
                for cell in row:
                    yield cell["text"], cell.get("marks", [])


def parse_epub(epub_path: str, slug: str | None = None) -> ParsedBook:
    with zipfile.ZipFile(epub_path) as zip_file:
        pkg = parse_package(zip_file)
        toc_entries = parse_toc(zip_file, pkg)
        kinds = parse_kinds(zip_file, pkg)
        styles = collect_styles(zip_file, pkg.css_paths)

        book_slug = slugify(slug) if slug else slugify(epub_path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
        if not book_slug:
            raise ValueError("Could not derive a slug — pass one explicitly.")

        assembler = _Assembler(zip_file, pkg)
        claimed_paths = _collect_paths(toc_entries)
        assembler.extract(styles, claimed_paths)
        if not assembler.files:
            raise ValueError("No readable content documents found in this EPUB.")

        _merge_orphan_continuations(assembler, claimed_paths, kinds)
        _harvest_referenced_notes(assembler.files)
        slices = _compute_slices(toc_entries, assembler.files)

        top_by_anchor: dict[str, list[TocEntry]] = {}
        for entry in toc_entries:
            anchor = _anchor_path(entry)
            if anchor:
                top_by_anchor.setdefault(anchor, []).append(entry)

        sections: list[_Section] = []
        for path in assembler.file_order:
            if path in top_by_anchor:
                sections.extend(
                    _build_sections(assembler, top_by_anchor.pop(path), slices, kinds)
                )
            elif path in claimed_paths:
                continue  # claimed by a nested TOC entry built under its parent
            else:
                content = assembler.files[path]
                sections.append(
                    _Section(
                        id=assembler.next_id(), title=None,
                        kind=classify_kind(kinds.get(path)),
                        path=path, start=0, end=len(content.passages),
                    )
                )
        # Grouping-only top-level entries whose anchor file never appeared.
        for leftovers in top_by_anchor.values():
            sections.extend(_build_sections(assembler, leftovers, slices, kinds))

        sections = _prune_empty(sections)
        all_sections = _flatten(sections)
        content_sections = [s for s in all_sections if s.path and s.end > s.start]
        if not content_sections:
            raise ValueError("No sections with text content were found in this EPUB.")

        # Reading order before cover attachment — its fallback picks the
        # first front-matter section, which must mean first in the book.
        content_sections.sort(key=lambda s: (assembler.file_order.get(s.path, 1 << 30), s.start))

        cover_insert_section = None
        if pkg.cover_path:
            cover_insert_section = _attach_cover(
                content_sections, assembler.files, kinds, pkg.cover_path
            )
        notes = resolve_notes(
            [(s.id, s.passages(assembler.files)) for s in content_sections], assembler.files
        )
        _resolve_internal_links(content_sections, assembler.files)

        image_paths: list[str] = []
        for s in content_sections:
            for p in s.passages(assembler.files):
                if p.type == "image" and p.src and p.src not in image_paths:
                    image_paths.append(p.src)

        total_words = sum(
            len(p.text.split()) for s in content_sections for p in s.passages(assembler.files)
        )
        page_count = pkg.page_count_hint or max(1, round(total_words / 250))

        book = {
            "schemaVersion": 4,
            "id": book_slug,
            "slug": book_slug,
            "metadata": {
                "title": pkg.title or book_slug.replace("-", " ").title(),
                "author": ", ".join(pkg.authors),
                "description": pkg.description,
                "cover": pkg.cover_path or "",
                "language": pkg.language,
                "pageCountEstimate": page_count,
                **({"publishedYear": pkg.published_year} if pkg.published_year else {}),
            },
            "narrators": [],
            "sections": [_section_to_dict(s, assembler.files) for s in sections],
            "spine": [s.id for s in content_sections],
            "notes": [
                {"id": n.id, "sectionId": n.section_id, "marker": n.marker, "text": n.text}
                for n in notes
            ],
        }

        if cover_insert_section and pkg.cover_path:
            _prepend_cover_passage(book["sections"], cover_insert_section, pkg.cover_path)

        _check_invariants(book)
        validate.validate_book_document(book)
        return ParsedBook(book=book, image_paths=image_paths, cover_path=pkg.cover_path)
