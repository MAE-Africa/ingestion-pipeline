"""Splits a chapter's XHTML body into paragraph/heading/blockquote/image passages.

Extraction runs through Pandoc (`pypandoc` -> a locally vendored `pandoc`
binary, see `_VENDORED_PANDOC`) instead of hand-walking the raw XHTML with
lxml. Pandoc's HTML reader already resolves the two classes of corruption
that motivated this rewrite:

- A `<?pagebreak number="ix"?>` processing instruction (common in
  Calibre/PDF-converted EPUBs) used to get parsed by lxml.html's bogus-comment
  fallback and leak its literal `?pagebreak number="ix"?` text into the
  paragraph. Pandoc represents it as a `RawInline`, structurally separate from
  the `Str`/`Space` text stream, so it's dropped for free by only ever
  reading Str/Space/etc. out of the AST.
- Encoding: Pandoc reads the chapter file itself (via a temp file, see
  `_convert_to_pandoc_ast`) and does its own charset sniffing rather than
  this module guessing, sidestepping the class of mojibake that comes from
  assuming the wrong source encoding.

What's still bespoke here: mapping Pandoc's generic Block/Inline AST onto this
app's Passage/Mark/Note model (marks for em/strong/note-refs, image+caption
passages, note-body harvesting). Pandoc's own Para-vs-Plain classification
already does the job the old WRAPPER_TAGS/_is_leaf_block heuristic did by
hand (a `<div>` holding only inline content becomes a leaf `Plain` block;
one holding further block children stays a pure `Div` wrapper) — so that
heuristic doesn't need porting at all.

One real gap this rewrite had to work around: Pandoc's AST only keeps
id/class/epub:type (an "Attr") on a handful of block types — Div, Header,
CodeBlock, Table — never on Para/Plain. Plenty of real EPUBs mark a note
body or an image caption on a bare `<p class="...">` rather than a
`<div>`/`<aside>` (Deng Xiaoping's `<p class="note2ab">`, a `<p
class="fcaption">` caption sibling); left alone, that class would vanish
before this module ever sees the AST, silently turning hundreds of notes
into ordinary paragraphs. `_promote_marked_elements` retags any such element
to `<div>` (keeping every attribute) before pandoc ever parses the file, so
the signal survives as a Div's Attr instead of being discarded.

A second gap, found the same way: Pandoc's HTML reader has a handful of
undocumented "this element's content is redundant, drop it" special cases —
`epub:type="titlepage"` and `role="doc-endnotes"` both make it return zero
blocks for that element, silently losing whatever real content the source
book actually put there (a real title page's author/title text; an entire
book's worth of `<li epub:type="endnote">` endnotes wrapped in a
`role="doc-endnotes"` region). Both are neutralized by rewriting the
triggering attribute value before pandoc ever parses the file — see
`_TITLEPAGE_TYPE`/`_DOC_ENDNOTES_ROLE`.

Lists (`<ul>`/`<ol>`) walk the same way the old lxml walker did: a `<li>`
itself was never a recognized block, but content nested inside it (most
commonly a `<p>`, as in an index or bibliography's `<ul><li><p>Entry,
12</p></li></ul>`) still surfaces as ordinary passages by recursing through
it, and a note-body `<li>` (`_plain_note_body_id`) is diverted to
`raw_notes`. A bare `<li>text</li>` with no nested block element at all
still produces nothing — same limit the old walker had, since it never
captured raw text at that recursion depth either.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pypandoc
from lxml import etree
from lxml import html as lxml_html

from ._html import collapse_ws

NOTE_BODY_HINTS = ("footnote", "endnote", "note")
CAPTION_HINT = "caption"

# A locally vendored pandoc binary (see project README / setup) — avoids
# depending on a system install (Homebrew has no bottle for this box's macOS
# version and falls back to compiling the whole GHC toolchain from source).
_VENDORED_PANDOC = Path(__file__).resolve().parents[3] / ".bin" / "pandoc"
if _VENDORED_PANDOC.exists():
    os.environ.setdefault("PYPANDOC_PANDOC", str(_VENDORED_PANDOC))


@dataclass
class Mark:
    start: int
    end: int
    kind: str  # "em" | "strong" | "note"
    note_ref: str | None = None  # raw href; resolved to a Note.id later


@dataclass
class ExtractedPassage:
    type: str  # "paragraph" | "heading" | "blockquote" | "image"
    text: str
    marks: list[Mark] = field(default_factory=list)
    level: int | None = None  # heading passages only; source h1-h6 depth
    src: str | None = None  # image passages only; zip-internal path until rewritten
    caption: str | None = None  # image passages only


@dataclass
class ExtractionResult:
    passages: list[ExtractedPassage] = field(default_factory=list)
    raw_notes: dict[str, str] = field(default_factory=dict)  # id -> note body text


def _resolve_href(base_dir: str, href: str) -> str:
    if re.match(r"^(https?:|data:)", href):
        return href
    return posixpath.normpath(posixpath.join(base_dir, href))


# --- Pandoc AST plumbing -----------------------------------------------

_TITLEPAGE_TYPE = re.compile(rb'epub:type\s*=\s*(["\'])\s*titlepage\s*\1')
# role="doc-endnotes" (the ARIA landmark for a whole endnotes region, e.g.
# Specters of Marx's `<section role="doc-endnotes">` wrapping its `<ol>` of
# `<li epub:type="endnote">` entries) makes pandoc's HTML reader drop the
# element's entire content — verified against pandoc 3.10 with a minimal
# `<section role="doc-endnotes"><ol><li>...</li></ol></section>` repro:
# blocks come back empty. Unlike the titlepage case this is an *exact*-value
# match, not a substring one, and role="doc-footnotes" (tested the same way)
# is unaffected — only the plural "doc-endnotes" landmark role is special.
_DOC_ENDNOTES_ROLE = re.compile(rb'role\s*=\s*(["\'])\s*doc-endnotes\s*\1')
_ELEMENT_HINTS = NOTE_BODY_HINTS + (CAPTION_HINT,)
# epub:type="noteref" (the EPUB3-standard *reference* marker, e.g. the <sup>
# <a> a reader clicks) contains "note" as a substring and would otherwise
# get wrongly caught by NOTE_BODY_HINTS and promoted from inline <a> to
# block-level <div> — corrupting it into invalid markup nested inside <sup>
# and destroying its Link-ness before pandoc ever sees it. A reference
# marker is never itself a note body, so it's excluded outright.
_NOTE_REF_MARKERS = ("noteref", "footnoteref", "endnoteref", "fnref")
# Tags whose parent requires them to keep their specific tag name — retagging
# e.g. a `<li epub:type="endnote">` to `<div>` (some books, e.g. Specters of
# Marx, mark every endnote as an `<ol><li epub:type="endnote">`) produces a
# <div> as direct content of <ol>, which isn't valid list content; pandoc's
# HTML reader then silently drops the entire list rather than recovering.
# These are left untouched and picked up via `_scan_note_body_ids` instead.
_STRUCTURAL_TAGS = {"li", "td", "th", "tr", "dt", "dd"}

# EPUB content documents are required to be UTF-8 (or UTF-16, always
# self-declared via BOM/XML decl) per the OCF spec. Some real-world books
# (commonly ones that have been through Adobe DRM stripping — recognizable
# by a leftover `Adept.expected.resource` meta tag) omit any XML declaration
# or `<meta charset>`, leaving libxml2's HTML parser with no signal at all;
# its fallback in that case is ISO-8859-1, which misreads UTF-8 multibyte
# sequences (e.g. curly quotes) as separate Latin-1/cp1252 characters. Since
# `etree.tostring(..., encoding="utf-8")` below then re-encodes those
# already-wrong characters, the result is well-formed but corrupted
# ("mojibake") UTF-8 by the time pandoc reads it — pandoc's own charset
# sniffing is innocent, it's just faithfully parsing bytes we mangled first.
# Passing this parser instead of letting lxml guess sidesteps the guess
# entirely.
_HTML_PARSER = lxml_html.HTMLParser(encoding="utf-8")


def _promote_marked_elements(data: bytes) -> bytes:
    """Retags any element whose own epub:type/class looks like a note body
    or caption to `<div>`, keeping every attribute — see the module
    docstring for why (Pandoc discards id/class/epub:type on Para/Plain,
    which is what a bare `<p class="note2ab">` or `<p class="fcaption">`
    becomes). Best-effort: an unparseable fragment is passed through
    unchanged rather than failing the whole chapter's extraction."""
    try:
        root = lxml_html.fromstring(data, parser=_HTML_PARSER)
    except etree.XMLSyntaxError:
        return data
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag == "div" or tag in _STRUCTURAL_TAGS:
            continue
        epub_type = (el.get("epub:type") or "").lower()
        class_ = (el.get("class") or "").lower()
        combined = f"{epub_type} {class_}"
        if any(marker in combined for marker in _NOTE_REF_MARKERS):
            continue
        if any(hint in combined for hint in _ELEMENT_HINTS):
            el.tag = "div"
    return etree.tostring(root, encoding="utf-8")


def _scan_note_body_ids(data: bytes) -> set[str]:
    """IDs of every element in the raw source whose own epub:type/class
    looks like a note body (excluding reference markers), regardless of
    tag — the id-only fallback for `_STRUCTURAL_TAGS` elements that
    `_promote_marked_elements` deliberately leaves untouched. Pandoc still
    preserves such an element's id (wrapped in an inline Span) even though
    it drops its class/epub:type, so `_walk_blocks` can recognize that Span
    as a note body by id membership in this set alone."""
    try:
        root = lxml_html.fromstring(data, parser=_HTML_PARSER)
    except etree.XMLSyntaxError:
        return set()
    ids: set[str] = set()
    for el in root.iter():
        if not isinstance(el.tag, str) or not el.get("id"):
            continue
        epub_type = (el.get("epub:type") or "").lower()
        class_ = (el.get("class") or "").lower()
        combined = f"{epub_type} {class_}"
        if any(marker in combined for marker in _NOTE_REF_MARKERS):
            continue
        if any(hint in combined for hint in NOTE_BODY_HINTS):
            ids.add(el.get("id"))
    return ids


def _convert_to_pandoc_ast(body_html: bytes | str) -> tuple[dict, set[str]]:
    data = body_html.encode("utf-8") if isinstance(body_html, str) else body_html
    known_note_ids = _scan_note_body_ids(data)
    # Pandoc's HTML reader silently drops the entire contents of any element
    # whose epub:type contains "titlepage" as a substring (it assumes a
    # title page is redundant with metadata it generates itself) — verified
    # against pandoc 3.10 by diffing output with/without this attribute
    # value; a replacement value that still contains "titlepage" (e.g.
    # "titlepage-content") triggers the exact same drop, so the substitute
    # must not contain the substring at all. A real book's title page
    # (author/title/publisher, sometimes a cover image) is still
    # reading-flow content here, so the marker is neutralized before pandoc
    # ever sees it rather than losing that page's passages outright.
    data = _TITLEPAGE_TYPE.sub(b'epub:type="frontmatter"', data)
    data = _DOC_ENDNOTES_ROLE.sub(b'role="doc-endnotes-region"', data)
    data = _promote_marked_elements(data)
    with tempfile.NamedTemporaryFile(suffix=".xhtml", delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        raw_json = pypandoc.convert_file(tmp_path, to="json", format="html")
    finally:
        os.unlink(tmp_path)
    return json.loads(raw_json), known_note_ids


def _all_text(node) -> str:
    """Flattens every Str/Space run anywhere under `node` (a Block, Inline,
    or list of either) into plain text, ignoring marks. Mirrors the old
    lxml `clean_text` (element.text_content()) — used for note bodies, image
    alt text, and captions, where marks don't matter, only the words do.
    RawInline nodes (`c: ["html", "..."]`) are skipped automatically since
    their payload is a bare string, not a dict/list this walk descends into.
    """
    parts: list[str] = []

    def visit(n) -> None:
        if isinstance(n, dict):
            t = n.get("t")
            if t == "Str":
                parts.append(n["c"])
            elif t in ("Space", "SoftBreak", "LineBreak"):
                parts.append(" ")
            c = n.get("c")
            if isinstance(c, list):
                for item in c:
                    visit(item)
        elif isinstance(n, list):
            for item in n:
                visit(item)

    visit(node)
    return collapse_ws("".join(parts))


def _collect_ids(node) -> list[str]:
    """Every Attr id anywhere under `node`, regardless of node type — mirrors
    the old `child.iter()` sweep that picked up a note's id whether it lived
    on the body element itself or on a marker anchor nested inside it."""
    ids: list[str] = []
    _ATTR_POSITION = {"Div": 0, "Header": 1, "CodeBlock": 0, "Span": 0, "Link": 0, "Image": 0, "Code": 0}

    def visit(n) -> None:
        if isinstance(n, dict):
            t = n.get("t")
            c = n.get("c")
            if t in _ATTR_POSITION and isinstance(c, list):
                attr = c[_ATTR_POSITION[t]]
                if isinstance(attr, list) and attr and attr[0]:
                    ids.append(attr[0])
            if isinstance(c, list):
                for item in c:
                    visit(item)
        elif isinstance(n, list):
            for item in n:
                visit(item)

    visit(node)
    return ids


def _attr_is_note_body(attr: list) -> bool:
    _id, classes, kvs = attr
    epub_type = next((v for k, v in kvs if k.lower() == "epub:type"), "").lower()
    class_str = " ".join(classes).lower()
    return any(hint in epub_type or hint in class_str for hint in NOTE_BODY_HINTS)


def _has_nested_note_body(blocks: list) -> bool:
    """True if any descendant Div is itself independently note-body-flagged.
    A page's outer `<section epub:type="footnotes">` wrapping several
    `<aside epub:type="footnote">` bodies would otherwise match
    `_attr_is_note_body` too (its epub:type value "footnotes" contains the
    substring "footnote") and swallow every footnote on the page into one
    concatenated blob keyed under all of their ids. Only harvest at the
    innermost note-body node — a wrapper with note-body children is just a
    wrapper."""
    for b in blocks:
        if b.get("t") == "Div":
            attr, inner = b["c"]
            if _attr_is_note_body(attr) or _has_nested_note_body(inner):
                return True
    return False


def _attr_is_caption(attr: list) -> bool:
    _id, classes, kvs = attr
    epub_type = next((v for k, v in kvs if k.lower() == "epub:type"), "").lower()
    class_str = " ".join(classes).lower()
    return CAPTION_HINT in epub_type or CAPTION_HINT in class_str


def _is_note_ref(attr: list, href: str | None, text_len: int) -> bool:
    _id, classes, kvs = attr
    epub_type = next((v for k, v in kvs if k.lower() == "epub:type"), "").lower()
    if "noteref" in epub_type or "noteref" in " ".join(classes).lower():
        return True
    return bool(href) and "#" in href and text_len <= 4


def _find_link_in_inlines(inlines: list):
    for node in inlines:
        t = node.get("t")
        if t == "Link":
            return node
        if t in ("Span", "Emph", "Strong", "Underline", "SmallCaps", "Strikeout"):
            c = node["c"]
            nested = c[1] if t == "Span" else c
            found = _find_link_in_inlines(nested)
            if found:
                return found
    return None


class _InlineWalker:
    """Mirrors extractTextAndMarks in passages.ts: walks inline content
    accumulating plain text plus (start, end) mark spans into it, then trims
    and re-bases the marks onto the trimmed string.
    """

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._marks: list[Mark] = []
        # Set while walking inside a Superscript that already claimed a
        # nested Link as its note marker, so that Link's own dispatch
        # doesn't add a second, duplicate "note" mark for the same span.
        self._suppress_link_note = False

    def _length(self) -> int:
        return sum(len(c) for c in self._chunks)

    def _append(self, text: str) -> None:
        if text:
            self._chunks.append(text)

    def walk_list(self, inlines: list) -> None:
        for node in inlines:
            self._walk_one(node)

    def _walk_one(self, node: dict) -> None:
        t = node.get("t")
        c = node.get("c")

        if t == "Str":
            self._append(c)
        elif t in ("Space", "SoftBreak", "LineBreak"):
            self._append(" ")
        elif t == "Image":
            _attr, alt_inlines, _target = c
            self._append(collapse_ws(_all_text(alt_inlines)))
        elif t == "Superscript":
            link = _find_link_in_inlines(c)
            start = self._length()
            if link is not None:
                prev = self._suppress_link_note
                self._suppress_link_note = True
                self.walk_list(c)
                self._suppress_link_note = prev
                end = self._length()
                href = link["c"][2][0]
                if end > start:
                    self._marks.append(Mark(start=start, end=end, kind="note", note_ref=href))
            else:
                self.walk_list(c)
        elif t == "Link":
            attr, inlines, target = c
            href = target[0]
            start = self._length()
            self.walk_list(inlines)
            end = self._length()
            if not self._suppress_link_note and end > start and _is_note_ref(attr, href, end - start):
                self._marks.append(Mark(start=start, end=end, kind="note", note_ref=href))
        elif t in ("Emph", "Strong"):
            start = self._length()
            self.walk_list(c)
            end = self._length()
            if end > start:
                self._marks.append(Mark(start=start, end=end, kind="em" if t == "Emph" else "strong"))
        elif t == "Span":
            self.walk_list(c[1])
        elif t in ("Underline", "SmallCaps", "Strikeout", "Subscript"):
            self.walk_list(c)
        elif t == "Quoted":
            self.walk_list(c[1])
        elif t == "Cite":
            self.walk_list(c[1])
        # RawInline (pagebreak PIs and other embedded raw markup), Note,
        # Math, etc. intentionally produce no text — same as the old walker
        # silently dropping any inline tag it didn't recognize.

    def result(self) -> tuple[str, list[Mark]]:
        text = "".join(self._chunks)
        trimmed = text.strip()
        trim_start = len(text) - len(text.lstrip())
        marks: list[Mark] = []
        for m in self._marks:
            start, end = m.start - trim_start, m.end - trim_start
            if end <= 0 or start >= len(trimmed):
                continue
            marks.append(
                Mark(
                    start=max(0, start),
                    end=min(len(trimmed), end),
                    kind=m.kind,
                    note_ref=m.note_ref,
                )
            )
        return trimmed, marks


def _walk_inline_from_blocks(blocks: list, walker: _InlineWalker) -> None:
    """Flattens every Para/Plain run found anywhere under `blocks` into one
    running inline walk — used for BlockQuote, which pandoc represents as a
    list of Blocks rather than a single Inline run. Matches the old walker's
    behavior of treating a blockquote's entire subtree as one passage."""
    for b in blocks:
        t = b.get("t")
        if t in ("Para", "Plain"):
            walker.walk_list(b["c"])
        elif t == "BlockQuote":
            _walk_inline_from_blocks(b["c"], walker)
        elif t == "Div":
            _walk_inline_from_blocks(b["c"][1], walker)


def _para_is_single_image(inlines: list) -> dict | None:
    imgs = [n for n in inlines if n.get("t") == "Image"]
    if len(imgs) != 1:
        return None
    for n in inlines:
        if n is imgs[0]:
            continue
        if n.get("t") not in ("Space", "SoftBreak", "LineBreak"):
            return None
    return imgs[0]


def _image_from_node(img_node: dict, chapter_dir: str) -> ExtractedPassage:
    _attr, alt_inlines, target = img_node["c"]
    src, _title = target
    return ExtractedPassage(
        type="image",
        text=collapse_ws(_all_text(alt_inlines)),
        src=_resolve_href(chapter_dir, src) if src else None,
    )


def _as_single_image(blocks: list) -> dict | None:
    """If `blocks` reduces to exactly one leaf image and nothing else of
    substance (recursing through pure Div wrappers), returns that Image
    inline node — the Div-level equivalent of `_para_is_single_image`, for
    a `<div class="image"><img/></div>` convention where the image isn't
    wrapped in a `<figure>`."""
    found: list[dict | None] = []

    def visit(bs: list) -> None:
        for b in bs:
            t = b.get("t")
            if t in ("Para", "Plain"):
                img = _para_is_single_image(b["c"])
                if img is not None:
                    found.append(img)
                elif any(n.get("t") not in ("Space", "SoftBreak", "LineBreak") for n in b["c"]):
                    found.append(None)  # real non-image content disqualifies
            elif t == "Div":
                visit(b["c"][1])
            else:
                found.append(None)

    visit(blocks)
    if len(found) == 1 and found[0] is not None:
        return found[0]
    return None


def _maybe_absorb_caption(image: ExtractedPassage, blocks: list, i: int, out: ExtractionResult) -> int:
    """Appends `image`, absorbing an immediately-following sibling `<div
    class="...caption...">` (post `_promote_marked_elements`, this also
    covers a source `<p class="fcaption">`) as its caption when the image
    doesn't already have one from its own `<figure>` markup. Returns how
    many extra sibling indices were consumed."""
    nxt = blocks[i + 1] if i + 1 < len(blocks) else None
    consumed = 0
    if image.caption is None and nxt is not None and nxt.get("t") == "Div":
        attr, inner_blocks = nxt["c"]
        if _attr_is_caption(attr):
            cap_text = _all_text(inner_blocks)
            if cap_text:
                image.caption = cap_text
                consumed = 1
    out.passages.append(image)
    return consumed


def _find_image_in_blocks(blocks: list) -> dict | None:
    for b in blocks:
        t = b.get("t")
        if t in ("Para", "Plain"):
            for n in b["c"]:
                if n.get("t") == "Image":
                    return n
        elif t == "Div":
            found = _find_image_in_blocks(b["c"][1])
            if found:
                return found
    return None


def _extract_image_from_figure(figure_block: dict, chapter_dir: str) -> ExtractedPassage | None:
    _attr, caption, inner_blocks = figure_block["c"]
    img_node = _find_image_in_blocks(inner_blocks)
    if img_node is None:
        return None
    image = _image_from_node(img_node, chapter_dir)
    try:
        _short_caption, cap_blocks = caption
        cap_text = _all_text(cap_blocks)
        if cap_text:
            image.caption = cap_text
    except (TypeError, ValueError):
        pass
    return image


def _plain_note_body_id(block: dict, known_note_ids: set[str]) -> str | None:
    """A `<li epub:type="endnote" id="x">...</li>` (left as `<li>` by
    `_promote_marked_elements` — see `_STRUCTURAL_TAGS`) surfaces from
    pandoc as `Plain`/`Para` wrapping a `Span` that carries the id but not
    the epub:type/class that would normally flag it. Recognized here by id
    membership in the pre-scanned `known_note_ids` set instead."""
    if block.get("t") not in ("Plain", "Para"):
        return None
    for n in block["c"]:
        if n.get("t") == "Span":
            span_id = n["c"][0][0]
            if span_id and span_id in known_note_ids:
                return span_id
    return None


def _walk_list_items(
    items: list, chapter_dir: str, out: ExtractionResult, known_note_ids: set[str]
) -> None:
    """A bare `<li>` itself was never one of the old lxml walker's BLOCK_TAGS
    either, but that walker's fallback ("an unrecognized tag is just
    recursed through") still reached a `<p>` nested inside it — e.g. a
    `<ul class="index"><li><p>Entry, 12, 34</p></li></ul>` bibliography or
    index, a common convention. Recursing into each item's blocks the same
    way `_walk_blocks` recurses into a Div preserves that: ordinary content
    still surfaces as passages, while a note-body `<li>` (see
    `_plain_note_body_id`) is diverted into `raw_notes` instead."""
    for item_blocks in items:
        remaining_blocks = []
        for b in item_blocks:
            note_id = _plain_note_body_id(b, known_note_ids)
            if note_id:
                out.raw_notes[note_id] = _all_text(b)
            else:
                remaining_blocks.append(b)
        _walk_blocks(remaining_blocks, chapter_dir, out, known_note_ids)


def _walk_blocks(blocks: list, chapter_dir: str, out: ExtractionResult, known_note_ids: set[str]) -> None:
    i = 0
    n = len(blocks)
    while i < n:
        block = blocks[i]
        t = block.get("t")
        c = block.get("c")

        if t in ("Para", "Plain"):
            note_id = _plain_note_body_id(block, known_note_ids)
            if note_id:
                out.raw_notes[note_id] = _all_text(c)
                i += 1
                continue
            img = _para_is_single_image(c)
            if img is not None:
                image = _image_from_node(img, chapter_dir)
                i += 1 + _maybe_absorb_caption(image, blocks, i, out)
                continue
            walker = _InlineWalker()
            walker.walk_list(c)
            text, marks = walker.result()
            if text:
                out.passages.append(ExtractedPassage(type="paragraph", text=text, marks=marks))
            i += 1

        elif t == "Header":
            level, _attr, inlines = c
            walker = _InlineWalker()
            walker.walk_list(inlines)
            text, marks = walker.result()
            if text:
                out.passages.append(
                    ExtractedPassage(type="heading", text=text, marks=marks, level=level)
                )
            i += 1

        elif t == "BlockQuote":
            walker = _InlineWalker()
            _walk_inline_from_blocks(c, walker)
            text, marks = walker.result()
            if text:
                out.passages.append(ExtractedPassage(type="blockquote", text=text, marks=marks))
            i += 1

        elif t == "Figure":
            image = _extract_image_from_figure(block, chapter_dir)
            if image is not None:
                i += 1 + _maybe_absorb_caption(image, blocks, i, out)
                continue
            _walk_blocks(c[2], chapter_dir, out, known_note_ids)
            i += 1

        elif t == "Div":
            attr, inner_blocks = c
            if _attr_is_note_body(attr) and not _has_nested_note_body(inner_blocks):
                body_text = _all_text(inner_blocks)
                note_ids = [attr[0]] + _collect_ids(inner_blocks)
                for note_id in note_ids:
                    if note_id:
                        out.raw_notes[note_id] = body_text
                i += 1
                continue
            if _attr_is_caption(attr):
                # A caption div not immediately following an image (or an
                # image that didn't qualify as a lone-image leaf) — still
                # shouldn't leak into the reading flow as an ordinary
                # paragraph on its own.
                i += 1
                continue
            img = _as_single_image(inner_blocks)
            if img is not None:
                image = _image_from_node(img, chapter_dir)
                i += 1 + _maybe_absorb_caption(image, blocks, i, out)
                continue
            _walk_blocks(inner_blocks, chapter_dir, out, known_note_ids)
            i += 1

        elif t == "OrderedList":
            _walk_list_items(c[1], chapter_dir, out, known_note_ids)
            i += 1

        elif t == "BulletList":
            _walk_list_items(c, chapter_dir, out, known_note_ids)
            i += 1

        else:
            # RawBlock, HorizontalRule, CodeBlock, Table, DefinitionList,
            # LineBlock: not part of this reader's content model yet — same
            # as the old walker, which had no handling for any of these and
            # silently produced no passages for them.
            i += 1


def extract_passages(body_html: bytes | str, chapter_dir: str = "") -> ExtractionResult:
    doc, known_note_ids = _convert_to_pandoc_ast(body_html)
    out = ExtractionResult()
    _walk_blocks(doc.get("blocks", []), chapter_dir, out, known_note_ids)
    return out
