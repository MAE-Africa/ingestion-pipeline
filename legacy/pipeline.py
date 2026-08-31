"""Orchestrates: parse epub -> BookDocument dict -> validate -> publish.

Content-first, chapter-agnostic (see ingestion.md): builds a Section tree
mirroring the EPUB's own nav structure at whatever depth it actually has,
rather than forcing every spine item into a flat, numbered "chapter" slot.
Replaces lib/epub/ingest.ts.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field

from . import output, validate
from .epub import assets
from .epub.container import find_opf_path
from .epub.nav import TocNode, classify_kind, parse_landmarks, parse_toc_tree
from .epub.notes import Mark, resolve_notes
from .epub.opf import ManifestItem, OpfData, parse_opf
from .epub.passages import ExtractedPassage, extract_passages
from .epub.styles import StyleClasses, parse_style_classes

_COMBINING_MARKS = re.compile(r"[̀-ͯ]")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def slugify(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text)
    stripped = _COMBINING_MARKS.sub("", normalized).lower()
    return _NON_ALNUM.sub("-", stripped).strip("-")


@dataclass
class _SectionBuild:
    id: str
    href: str | None
    title: str | None
    kind: str
    passages: list[ExtractedPassage]
    # True when this leaf's own source file contributed note bodies to
    # raw_notes — a titled TOC entry whose *entire* content is note bodies
    # (a genuine back-matter "Notes"/endnotes chapter) still needs a page in
    # spine even though `passages` came back empty; see all_leaves below.
    contributed_notes: bool = False
    children: list["_SectionBuild"] = field(default_factory=list)


def _mark_to_dict(m: Mark) -> dict:
    d: dict = {"start": m.start, "end": m.end, "kind": m.kind}
    if m.kind == "note" and m.note_ref:  # note_ref holds the resolved Note.id past resolve_notes()
        d["noteId"] = m.note_ref
    if m.kind == "link" and m.href:
        d["href"] = m.href
    if m.kind == "link" and m.internal:
        d["internal"] = True
    if m.kind == "link" and m.section_id:
        d["sectionId"] = m.section_id
    if m.kind == "link" and m.fragment_id:
        d["fragmentId"] = m.fragment_id
    return d


def _passage_to_dict(p: ExtractedPassage, passage_id: str, index: int) -> dict:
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
        d["table"] = p.table
    if p.definitions:
        d["definitions"] = p.definitions
    return d


def _collect_hrefs(nodes: list[TocNode]) -> set[str]:
    hrefs: set[str] = set()
    for n in nodes:
        if n.href:
            hrefs.add(n.href)
        hrefs |= _collect_hrefs(n.children)
    return hrefs


def _anchor_href(node: TocNode) -> str | None:
    """The spine href this node should be positioned at — its own, or (for a
    pure grouping node with no page of its own, e.g. <span>Part One</span>
    with no link) its first descendant's, so a grouping-only Part still
    lands at the right point in spine order."""
    if node.href:
        return node.href
    for child in node.children:
        anchor = _anchor_href(child)
        if anchor:
            return anchor
    return None


class _Builder:
    def __init__(
        self,
        zip_file: zipfile.ZipFile,
        spine_items: dict[str, ManifestItem],
        opf_dir: str,
        kind_by_href: dict[str, str],
        style_classes: StyleClasses | None = None,
    ) -> None:
        self._zip = zip_file
        self._spine_items = spine_items
        self._opf_dir = opf_dir
        self._kind_by_href = kind_by_href
        self._style_classes = style_classes
        self._counter = 0
        self.raw_notes: dict[str, str] = {}

    def _next_id(self) -> str:
        self._counter += 1
        return f"sec-{self._counter}"

    def _parse(self, href: str) -> tuple[list[ExtractedPassage], bool]:
        item = self._spine_items[href]
        full_path = self._opf_dir + item.href
        try:
            html_bytes = self._zip.read(full_path)
        except KeyError:
            return [], False
        section_dir = posixpath.dirname(full_path) + "/" if "/" in full_path else ""
        extracted = extract_passages(html_bytes, section_dir, self._style_classes)
        self.raw_notes.update(extracted.raw_notes)
        return extracted.passages, bool(extracted.raw_notes)

    def build(self, node: TocNode, claim_content: bool = True) -> _SectionBuild:
        # claim_content=False is for a TocNode whose anchor href was already
        # parsed under an earlier sibling node pointing at the same spine
        # item (two TOC entries into one physical file) — the content isn't
        # re-parsed a second time (that would duplicate the body text across
        # two sections), but the node's own title/children still get a real
        # section so nothing from the TOC tree silently disappears.
        passages: list[ExtractedPassage] = []
        contributed_notes = False
        if claim_content and node.href and node.href in self._spine_items:
            passages, contributed_notes = self._parse(node.href)
        kind = classify_kind(self._kind_by_href.get(node.href)) if node.href else "unknown"
        children = [self.build(child) for child in node.children]
        return _SectionBuild(
            id=self._next_id(), href=node.href, title=node.title, kind=kind,
            passages=passages, contributed_notes=contributed_notes, children=children,
        )

    def build_unlisted(self, href: str) -> _SectionBuild:
        # No nav entry anywhere for this spine item. Deliberately no title —
        # guessing one from the page's own first heading was the source of
        # nonsense titles (a Table-of-Contents page's own listing text like
        # "Chapter 9" being mistaken for its own title).
        passages, contributed_notes = self._parse(href)
        return _SectionBuild(
            id=self._next_id(), href=href, title=None,
            kind=classify_kind(self._kind_by_href.get(href)),
            passages=passages, contributed_notes=contributed_notes, children=[],
        )


def _flatten(builds: list[_SectionBuild]) -> list[_SectionBuild]:
    out: list[_SectionBuild] = []
    for b in builds:
        out.append(b)
        out.extend(_flatten(b.children))
    return out


def _section_to_dict(b: _SectionBuild) -> dict:
    d: dict = {
        "id": b.id,
        "kind": b.kind,
        "passages": [_passage_to_dict(p, f"{b.id}-p{j}", j) for j, p in enumerate(b.passages)],
        "children": [_section_to_dict(c) for c in b.children],
    }
    if b.title:
        d["title"] = b.title
    return d


def _spine_content_items(opf: OpfData) -> dict[str, ManifestItem]:
    """Manifest items in true spine order, restricted to parseable content
    documents (skips the nav doc itself, images, stylesheets, etc.)."""
    result: dict[str, ManifestItem] = {}
    for idref in opf.spine:
        item = opf.manifest.get(idref)
        if item is None:
            continue
        if item.media_type not in ("application/xhtml+xml", "text/html"):
            continue
        if item.properties and "nav" in item.properties:
            continue
        result[item.href] = item
    return result


def _attach_cover_to_reading_section(
    leaves: list[_SectionBuild], kind_by_href: dict[str, str], cover_url: str
) -> None:
    """Make the OPF-declared cover authoritative in its reading-flow page.

    EPUBs commonly use a CSS/data-SVG proxy in the cover XHTML, which cannot
    be copied as a zip member. The package manifest is the canonical asset;
    this joins it back to the guide/landmark-designated cover page.
    """
    cover_leaves = [
        leaf for leaf in leaves
        if leaf.href and "cover" in (kind_by_href.get(leaf.href) or "").lower()
    ]
    if not cover_leaves:
        cover_leaves = [leaf for leaf in leaves if leaf.kind == "front"][:1]
    if not cover_leaves:
        return

    cover_section = cover_leaves[0]
    image = next((p for p in cover_section.passages if p.type == "image"), None)
    if image is None:
        cover_section.passages.insert(0, ExtractedPassage(type="image", text="", src=cover_url))
    else:
        image.src = cover_url


def _normalize_internal_links(leaves: list[_SectionBuild]) -> None:
    """Resolve EPUB archive locations once into reader section destinations.

    The extractor retains hrefs as normalized zip-relative paths. At this
    layer every destination section has a stable BookDocument id, so links
    no longer expose source filenames to the reader. External and unresolved
    targets deliberately keep `href` as a safe fallback.
    """
    section_by_href = {leaf.href: leaf.id for leaf in leaves if leaf.href}
    for source in leaves:
        for passage in source.passages:
            for mark in passage.marks:
                if mark.kind != "link" or not mark.href:
                    continue
                href = mark.href
                if re.match(r"^[a-z][a-z0-9+.-]*:", href, re.IGNORECASE) or href.startswith("//"):
                    continue
                path, _separator, fragment = href.partition("#")
                mark.internal = True
                mark.fragment_id = fragment or None
                target_href = path or source.href
                section_id = section_by_href.get(target_href)
                if not section_id:
                    continue
                mark.section_id = section_id
                mark.href = None


def ingest_epub(epub_path: str, slug_arg: str | None = None) -> dict:
    with zipfile.ZipFile(epub_path) as zip_file:
        opf_path = find_opf_path(zip_file)
        opf = parse_opf(zip_file, opf_path)
        toc_tree = parse_toc_tree(zip_file, opf.manifest, opf.opf_dir)
        # EPUB3 landmarks takes precedence over EPUB2 <guide> when a book has
        # both; guide entries landmarks doesn't cover still apply.
        kind_by_href = {**opf.guide, **parse_landmarks(zip_file, opf.manifest, opf.opf_dir)}

        slug = slugify(slug_arg) if slug_arg else slugify(posixpath.splitext(posixpath.basename(epub_path))[0])
        if not slug:
            raise ValueError("Could not derive a slug from the filename — pass one explicitly.")

        spine_items = _spine_content_items(opf)
        covered_hrefs = _collect_hrefs(toc_tree)
        # A list per anchor, not a single TocNode: two top-level TOC entries
        # occasionally resolve to the same spine href (e.g. a book listing
        # both a Part heading and its opening chapter as separate top-level
        # entries pointing at one file). A plain dict here would let the
        # second overwrite the first, silently dropping its title from the
        # output — see _Builder.build's claim_content for how the collision
        # is resolved without duplicating body content.
        top_level_by_anchor: dict[str, list[TocNode]] = {}
        for node in toc_tree:
            anchor = _anchor_href(node)
            if anchor:
                top_level_by_anchor.setdefault(anchor, []).append(node)

        style_classes = parse_style_classes(zip_file, opf.manifest, opf.opf_dir)
        builder = _Builder(zip_file, spine_items, opf.opf_dir, kind_by_href, style_classes)
        sections: list[_SectionBuild] = []
        for href in spine_items:
            if href in top_level_by_anchor:
                nodes = top_level_by_anchor[href]
                sections.append(builder.build(nodes[0]))
                for extra in nodes[1:]:
                    sections.append(builder.build(extra, claim_content=False))
            elif href in covered_hrefs:
                continue  # a nested child — built as part of its parent above
            else:
                sections.append(builder.build_unlisted(href))

        # A leaf normally needs its own passages to earn a spine slot (a
        # nav-covered page with no extractable text is just a divider/blank
        # page, not a reading stop). The one exception: a *titled* TOC entry
        # whose entire body turned out to be note bodies (an endnotes/back-
        # matter "Notes" chapter, entirely `<li>`/div note markup with no
        # prose of its own) still needs a spine slot — otherwise it's a real,
        # TOC-listed chapter that silently becomes unreachable even though
        # its note text is fully present in `book.notes`. An *untitled*
        # empty leaf (e.g. a per-chapter `chapter03-fn.xhtml` sidecar with no
        # TOC entry of its own) stays excluded — its notes are already
        # reachable inline via the citing passage, and it was never a
        # navigable chapter to begin with.
        all_leaves = [
            b for b in _flatten(sections) if b.passages or (b.title and b.contributed_notes)
        ]
        if not all_leaves:
            raise ValueError("No sections with text content were found in this EPUB.")

        cover_path = ""
        if opf.cover_href:
            try:
                cover_path = assets.copy_cover(zip_file, opf.opf_dir + opf.cover_href, slug)
            except KeyError:
                cover_path = ""
        if cover_path:
            _attach_cover_to_reading_section(all_leaves, kind_by_href, cover_path)

        notes = resolve_notes([(b.id, b.passages) for b in all_leaves], builder.raw_notes)
        _normalize_internal_links(all_leaves)

        all_image_passages = [p for b in all_leaves for p in b.passages if p.type == "image"]
        assets.copy_chapter_images(zip_file, all_image_passages, slug)

        # Authoritative linear reading order — sorted by true spine position
        # rather than trusting nav traversal order stays in lockstep with it.
        spine_index = {href: i for i, href in enumerate(spine_items)}
        spine = [b.id for b in sorted(all_leaves, key=lambda b: spine_index.get(b.href or "", 1 << 30))]

        total_words = sum(len(p.text.split()) for b in all_leaves for p in b.passages if p.text)
        # dc:format ("N Pages") is honored when present; otherwise a rough
        # estimate from word count, consistent with common e-reader heuristics.
        page_count_estimate = opf.page_count_estimate or max(1, round(total_words / 250))

        book = {
            "schemaVersion": 3,
            "id": slug,
            "slug": slug,
            "metadata": {
                "title": opf.title,
                "author": ", ".join(opf.authors),
                "description": opf.description,
                "cover": cover_path,
                "language": opf.language,
                "pageCountEstimate": page_count_estimate,
                **({"publishedYear": opf.published_year} if opf.published_year else {}),
            },
            # No pre-recorded narration from ingestion — the Reader falls back
            # to browser TTS for any section without an audio track, same as
            # the TS ingester, until `ingestion narrate` exists.
            "narrators": [],
            "sections": [_section_to_dict(b) for b in sections],
            "spine": spine,
            "notes": [
                {"id": n.id, "sectionId": n.section_id, "marker": n.marker, "text": n.text}
                for n in notes
            ],
        }

        validate.validate_book_document(book)
        return book


def _count_passages(sections: list[dict]) -> int:
    return sum(len(s["passages"]) + _count_passages(s["children"]) for s in sections)


def run(epub_path: str, slug_arg: str | None = None) -> None:
    book = ingest_epub(epub_path, slug_arg)
    out_path = output.write_book_document(book)
    total_passages = _count_passages(book["sections"])
    print(f'Ingested "{book["metadata"]["title"]}"')
    # print(
    #     f"  {len(book['spine'])} sections in spine, {len(book['sections'])} top-level entries, "
    #     f"{total_passages} passages, {len(book['notes'])} notes"
    #     + (f", cover -> {book['metadata']['cover']}" if book["metadata"]["cover"] else "")
    # )
