"""Splits a chapter's XHTML body into structured passages (paragraph, heading,
blockquote, image, list item, code, table, definition list, rule).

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
from .styles import StyleClasses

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
    kind: str  # "em" | "strong" | "link" | "note" | other inline formatting
    note_ref: str | None = None  # raw href; resolved to a Note.id later
    href: str | None = None  # preserved target for ordinary links
    section_id: str | None = None  # resolved reader destination for internal links
    fragment_id: str | None = None
    internal: bool = False


@dataclass
class ExtractedPassage:
    type: str  # paragraph, heading, quote, image, listItem, code, or rule
    text: str
    marks: list[Mark] = field(default_factory=list)
    level: int | None = None  # heading passages only; source h1-h6 depth
    src: str | None = None  # image passages only; zip-internal path until rewritten
    caption: str | None = None  # image passages only
    align: str | None = None  # explicit source text alignment
    list_level: int | None = None
    list_style: str | None = None
    list_start: int | None = None
    language: str | None = None
    table: dict | None = None
    definitions: list[dict] | None = None


@dataclass
class ExtractionResult:
    passages: list[ExtractedPassage] = field(default_factory=list)
    raw_notes: dict[str, str] = field(default_factory=dict)  # id -> note body text


def _resolve_href(base_dir: str, href: str) -> str:
    if re.match(r"^(https?:|data:)", href):
        return href
    path, separator, fragment = href.partition("#")
    resolved = posixpath.normpath(posixpath.join(base_dir, path)) if path else ""
    return f"{resolved}{separator}{fragment}" if separator else resolved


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
_ALIGNMENT_VALUES = ("left", "center", "right", "justify")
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
# The table-family tags are here for the same reason in the other direction:
# a `<table class="notes">` or `<table style="text-align:center">` retagged
# to <div> stops being a table at all.
_STRUCTURAL_TAGS = {
    "li", "td", "th", "tr", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "caption", "colgroup", "col",
}

# What each table-context element may directly contain. Anything else found
# there (most commonly a Calibre `<a id="filepos...">` anchor dropped between
# two `<tr>`s at an arbitrary byte offset) is invalid table content; a
# browser recovers by foster-parenting it out in front of the table, but
# pandoc's HTML reader gives up on the whole table instead and dumps its
# cells as loose Plain blocks — verified against pandoc 3.10 with Kicking
# Away the Ladder's Tables 3.1/3.5, which both vanished for exactly this.
_TABLE_ALLOWED_CHILDREN = {
    "table": {"caption", "colgroup", "col", "thead", "tbody", "tfoot", "tr"},
    "thead": {"tr"},
    "tbody": {"tr"},
    "tfoot": {"tr"},
    "tr": {"td", "th"},
}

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


def _foster_parent_table_strays(root) -> None:
    """Relocates any node that is invalid direct content of a
    table/thead/tbody/tfoot/tr to just before its `<table>` — the same
    recovery a browser's foster-parenting performs — so pandoc parses the
    table instead of abandoning it (see `_TABLE_ALLOWED_CHILDREN`). Moved
    anchors keep their ids, so internal-link fragments targeting them still
    resolve; stray bare text is wrapped in a `<p>` to survive serialization.
    Cell (`td`/`th`) content is unconstrained and never touched."""
    for table in root.iter("table"):
        parent = table.getparent()
        if parent is None:
            continue
        strays: list = []

        def scan(el) -> None:
            allowed = _TABLE_ALLOWED_CHILDREN[el.tag]
            if el.text and el.text.strip():
                strays.append(el.text)
            el.text = None
            for child in list(el):
                tag = child.tag.lower() if isinstance(child.tag, str) else None
                tail, child.tail = child.tail, None
                if tag in allowed:
                    if tag in _TABLE_ALLOWED_CHILDREN:
                        scan(child)
                elif tag is None:  # comment/PI — safe to discard outright
                    el.remove(child)
                else:
                    el.remove(child)
                    strays.append(child)
                if tail and tail.strip():
                    strays.append(tail)

        scan(table)
        insert_at = parent.index(table)
        for stray in strays:
            if isinstance(stray, str):
                p = lxml_html.Element("p")
                p.text = stray
                stray = p
            parent.insert(insert_at, stray)
            insert_at += 1


def _retag_emphasis_span(el, style_classes: StyleClasses | None) -> bool:
    """Rewrites a class/style-emphasized `<span>` to semantic `<i>`/`<b>` so
    pandoc surfaces it as Emph/Strong instead of a transparent Span — the
    only way Calibre-style emphasis (`.calibre2 { font-style: italic }`)
    survives into marks and the table-header heuristic. Spans carrying an id
    are left alone: pandoc keeps ids only on Span, and note-body recognition
    (`_plain_note_body_id`) depends on them."""
    if el.get("id"):
        return False
    classes = set((el.get("class") or "").split())
    style = (el.get("style") or "").lower().replace(" ", "")
    italic = "font-style:italic" in style or "font-style:oblique" in style
    bold = "font-weight:bold" in style or bool(re.search(r"font-weight:[6-9]00", style))
    if style_classes is not None:
        italic = italic or bool(classes & style_classes.italic)
        bold = bold or bool(classes & style_classes.bold)
    if not italic and not bold:
        return False
    el.tag = "i" if italic else "b"
    if italic and bold:
        inner = lxml_html.Element("b")
        inner.text = el.text
        el.text = None
        for child in list(el):
            el.remove(child)
            inner.append(child)
        el.append(inner)
    return True


def _promote_marked_elements(data: bytes, style_classes: StyleClasses | None = None) -> bytes:
    """Retags any element whose own epub:type/class looks like a note body
    or caption to `<div>`, keeping every attribute — see the module
    docstring for why (Pandoc discards id/class/epub:type on Para/Plain,
    which is what a bare `<p class="note2ab">` or `<p class="fcaption">`
    becomes). Also repairs invalid table content via
    `_foster_parent_table_strays` and resolves class-styled emphasis spans
    via `_retag_emphasis_span`. Best-effort: an unparseable fragment is
    passed through unchanged rather than failing the whole chapter's
    extraction."""
    try:
        root = lxml_html.fromstring(data, parser=_HTML_PARSER)
    except etree.XMLSyntaxError:
        return data
    if style_classes is not None:
        inline_css = [s.text for s in root.iter("style") if s.text]
        if inline_css:
            style_classes = style_classes.merged_with_inline(inline_css)
    _foster_parent_table_strays(root)
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag in _STRUCTURAL_TAGS:
            continue
        epub_type = (el.get("epub:type") or "").lower()
        class_ = (el.get("class") or "").lower()
        combined = f"{epub_type} {class_}"
        if any(marker in combined for marker in _NOTE_REF_MARKERS):
            continue
        if tag != "div" and any(hint in combined for hint in _ELEMENT_HINTS):
            el.tag = "div"
            continue
        if tag == "span" and _retag_emphasis_span(el, style_classes):
            continue
        style = (el.get("style") or "").lower().replace(" ", "")
        alignment = next((value for value in _ALIGNMENT_VALUES if f"text-align:{value}" in style), None)
        if tag == "center":
            alignment = "center"
        if alignment:
            el.tag = "div"
            el.set("class", f"{el.get('class', '')} ingestion-align-{alignment}".strip())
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


def _convert_to_pandoc_ast(
    body_html: bytes | str, style_classes: StyleClasses | None = None
) -> tuple[dict, set[str]]:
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
    data = _promote_marked_elements(data, style_classes)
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


def _block_is_note_body(block: dict, known_note_ids: set[str]) -> bool:
    """True when a Pandoc block is a leaf note body."""
    t = block.get("t")
    if t == "Plain":
        return _plain_note_body_id(block, known_note_ids) is not None
    if t == "Para":
        return _plain_note_body_id(block, known_note_ids) is not None or _para_note_body_id(block["c"]) is not None
    if t == "Div":
        attr, inner_blocks = block["c"]
        return _attr_is_note_body(attr) and not _has_nested_note_body(inner_blocks, known_note_ids)
    return False


def _has_nested_note_body(blocks: list, known_note_ids: set[str]) -> bool:
    """True if any descendant block is itself a note body.

    This keeps note-section wrappers such as `<section epub:type="footnotes">`
    from being mistaken for one giant note when their actual note bodies live
    in nested `li`/`aside` children. Only leaf note bodies are harvested; note
    containers are recursed through instead."""
    for b in blocks:
        if _block_is_note_body(b, known_note_ids):
            return True
        t = b.get("t")
        if t == "Div":
            _attr, inner = b["c"]
            if _has_nested_note_body(inner, known_note_ids):
                return True
        elif t == "OrderedList":
            for item_blocks in b["c"][1]:
                if _has_nested_note_body(item_blocks, known_note_ids):
                    return True
        elif t == "BulletList":
            for item_blocks in b["c"]:
                if _has_nested_note_body(item_blocks, known_note_ids):
                    return True
        elif t == "Figure":
            if _has_nested_note_body(b["c"][2], known_note_ids):
                return True
    return False


def _attr_is_caption(attr: list) -> bool:
    _id, classes, kvs = attr
    epub_type = next((v for k, v in kvs if k.lower() == "epub:type"), "").lower()
    class_str = " ".join(classes).lower()
    return CAPTION_HINT in epub_type or CAPTION_HINT in class_str


def _attr_alignment(attr: list) -> str | None:
    classes = attr[1]
    return next((value for value in _ALIGNMENT_VALUES if f"ingestion-align-{value}" in classes), None)


def _is_note_ref(attr: list, href: str | None, text_len: int) -> bool:
    _id, classes, kvs = attr
    epub_type = next((v for k, v in kvs if k.lower() == "epub:type"), "").lower()
    role = next((v for k, v in kvs if k.lower() == "role"), "").lower()
    # A fragment and a short marker are not enough: they are also the normal
    # shape of a cross-reference such as "2.6". Unlabelled legacy references
    # are upgraded later only if their target is actually harvested as a note.
    return "noteref" in epub_type or "noteref" in " ".join(classes).lower() or "doc-noteref" in role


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

    def __init__(self, chapter_dir: str = "") -> None:
        self._chapter_dir = chapter_dir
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
                start = self._length()
                self.walk_list(c)
                end = self._length()
                if end > start:
                    self._marks.append(Mark(start=start, end=end, kind="sup"))
        elif t == "Link":
            attr, inlines, target = c
            href = _resolve_href(self._chapter_dir, target[0])
            start = self._length()
            self.walk_list(inlines)
            end = self._length()
            if not self._suppress_link_note and end > start and _is_note_ref(attr, href, end - start):
                self._marks.append(Mark(start=start, end=end, kind="note", note_ref=href))
            elif end > start:
                self._marks.append(Mark(start=start, end=end, kind="link", href=href))
        elif t in ("Emph", "Strong"):
            start = self._length()
            self.walk_list(c)
            end = self._length()
            if end > start:
                self._marks.append(Mark(start=start, end=end, kind="em" if t == "Emph" else "strong"))
        elif t == "Span":
            self.walk_list(c[1])
        elif t in ("Underline", "Strikeout", "Subscript"):
            start = self._length()
            self.walk_list(c)
            end = self._length()
            if end > start:
                kind = {"Underline": "underline", "Strikeout": "strike", "Subscript": "sub"}[t]
                self._marks.append(Mark(start=start, end=end, kind=kind))
        elif t == "SmallCaps":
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
                    href=m.href,
                    section_id=m.section_id,
                    fragment_id=m.fragment_id,
                    internal=m.internal,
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


def _para_note_body_id(inlines: list) -> str | None:
    """Back-matter note entries usually start with a direct anchor/link that
    carries the stable note id (e.g. `Introfnr1`), followed by the note text.
    Those paragraphs are the leaf note bodies we want to capture individually."""
    for node in inlines:
        t = node.get("t")
        if t in ("Space", "SoftBreak", "LineBreak"):
            continue
        if t != "Link":
            return None
        attr, _text_inlines, _target = node["c"]
        link_id = attr[0]
        if link_id:
            return link_id
        return None
    return None


def _walk_list_items(
    items: list,
    chapter_dir: str,
    out: ExtractionResult,
    known_note_ids: set[str],
    list_level: int,
    list_style: str,
    list_start: int | None = None,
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
        _walk_blocks(
            remaining_blocks,
            chapter_dir,
            out,
            known_note_ids,
            list_level=list_level,
            list_style=list_style,
            list_start=list_start if item_blocks is items[0] else None,
        )


def _cell_text(blocks) -> str:
    # Calibre pads cells with runs of literal NBSPs ("\xa0\xa0\xa0Country") as
    # fake column spacing; they are layout residue, not content, so cell text
    # normalizes them to plain spaces and trims — unlike prose passages,
    # where an NBSP can be genuinely meaningful (e.g. French punctuation).
    return collapse_ws(_all_text(blocks).replace("\xa0", " ")).strip()


def _table_cell(cell: list) -> dict:
    _attr, alignment, rowspan, colspan, blocks = cell
    alignment_name = alignment.get("t", "").removeprefix("Align").lower()
    result: dict = {"text": _cell_text(blocks)}
    if alignment_name and alignment_name != "default":
        result["align"] = alignment_name
    if rowspan != 1:
        result["rowspan"] = rowspan
    if colspan != 1:
        result["colspan"] = colspan
    return result


def _table_rows(rows: list) -> list[list[dict]]:
    # Pandoc rows are Attr + a list of cells. Cell content remains a list of
    # blocks, so this keeps the publisher's row/cell boundaries intact.
    return [[_table_cell(cell) for cell in row[1]] for row in rows]


def _emphasized_text(node) -> str:
    """Text that lives under a Strong/Emph anywhere in `node` — compared
    against the total text to decide whether a cell is entirely bold/italic."""
    parts: list[str] = []

    def visit(n) -> None:
        if isinstance(n, dict):
            t = n.get("t")
            if t in ("Strong", "Emph"):
                parts.append(_all_text(n["c"]))
                return
            if t == "Superscript":  # footnote markers aren't header content
                return
            c = n.get("c")
            if isinstance(c, list):
                for item in c:
                    visit(item)
        elif isinstance(n, list):
            for item in n:
                visit(item)

    visit(node)
    return "".join(parts)


def _squash(text: str) -> str:
    return re.sub(r"[\s\xa0]+", "", text)


def _row_is_emphasized_header(row: list) -> bool:
    """True when every non-empty cell's text sits entirely inside bold/italic
    formatting (ignoring superscript note markers) — the common convention
    for a header row in EPUBs that never use `<thead>`/`<th>` (Calibre/PDF
    conversions style header cells with nested bold/italic spans instead)."""
    saw_text = False
    for cell in row[1]:
        blocks = cell[4]
        total = _squash(_all_text(blocks))
        if not total:
            continue
        saw_text = True
        emphasized = _squash(_emphasized_text(blocks))
        if emphasized != total:
            return False
    return saw_text


def _table_from_block(c: list) -> dict:
    _attr, caption, _columns, head, bodies, foot = c
    result: dict = {"rows": []}
    caption_text = collapse_ws(_all_text(caption[1]).replace("\xa0", " ")).strip()
    if caption_text:
        result["caption"] = caption_text
    header_rows = _table_rows(head[1])
    for _body_attr, _row_head_columns, _head_rows, body_rows in bodies:
        # A first body row styled entirely bold/italic is a header the source
        # just never marked up as one — promote it so the reader can render
        # (and screen readers can announce) real column headers. Requiring a
        # non-emphasized second row keeps an entirely-bold table from losing
        # its first data row to a false promotion.
        if (
            not header_rows
            and len(body_rows) >= 2
            and _row_is_emphasized_header(body_rows[0])
            and not _row_is_emphasized_header(body_rows[1])
        ):
            header_rows = _table_rows(body_rows[:1])
            body_rows = body_rows[1:]
        result["rows"].extend(_table_rows(body_rows))
    if header_rows:
        result["header"] = header_rows
    footer_rows = _table_rows(foot[1])
    if footer_rows:
        result["footer"] = footer_rows
    return result


def _table_attr_is_presentation(attr: list) -> bool:
    """role="presentation"/"none" declares a layout table — its grid is
    visual arrangement, not data, so it must not render as a data table."""
    _id, _classes, kvs = attr
    role = next((v for k, v in kvs if k.lower() == "role"), "").lower()
    return role in ("presentation", "none")


# A bare "Table 3.1" / "Table A-2" / "Table XI" label paragraph.
_TABLE_LABEL = re.compile(r"^table\s+[a-z0-9]{1,4}([.\-–][a-z0-9]{1,4})*\s*$", re.IGNORECASE)
# A one-paragraph labeled caption: "Table 3.1. Introduction of ..." etc.
_TABLE_LABELED_CAPTION = re.compile(r"^table\s+[a-z0-9]{1,4}([.\-–][a-z0-9]{1,4})*[\s.:–—-]+\S", re.IGNORECASE)
_MAX_CAPTION_LEN = 160


def _absorb_preceding_caption(out: ExtractionResult, table: dict) -> None:
    """Claims a "Table N" label immediately preceding the table as its
    caption. Two shapes cover the common conventions: a single labeled
    paragraph ("Table 3.1. Introduction of ..."), or a bare label paragraph
    followed by a short title paragraph — Calibre emits the latter as two
    `<p>`s right before the `<table>`. Absorbed paragraphs move into
    `table["caption"]` rather than staying behind as orphaned prose."""
    if table.get("caption"):
        return
    p = out.passages
    if not p or p[-1].type != "paragraph":
        return
    last = p[-1].text
    if _TABLE_LABEL.match(last):
        table["caption"] = last
        p.pop()
    elif (
        len(p) >= 2
        and p[-2].type == "paragraph"
        and _TABLE_LABEL.match(p[-2].text)
        and len(last) <= _MAX_CAPTION_LEN
    ):
        table["caption"] = f"{p[-2].text.rstrip('.')}. {last}"
        del p[-2:]
    elif _TABLE_LABELED_CAPTION.match(last) and len(last) <= _MAX_CAPTION_LEN:
        table["caption"] = last
        p.pop()


def _iter_table_cell_blocks(c: list):
    """Yields each cell's block list from a Table AST node in reading order
    (head rows, then every body's rows, then foot rows) — used to flatten a
    layout table back into the normal block walk."""
    _attr, _caption, _columns, head, bodies, foot = c
    row_groups = [head[1]]
    for _body_attr, _row_head_columns, head_rows, body_rows in bodies:
        row_groups.append(head_rows)
        row_groups.append(body_rows)
    row_groups.append(foot[1])
    for rows in row_groups:
        for row in rows:
            for cell in row[1]:
                yield cell[4]


def _find_tables_in_blocks(blocks: list) -> list[dict]:
    found: list[dict] = []
    for b in blocks:
        t = b.get("t")
        if t == "Table":
            found.append(b)
        elif t == "BlockQuote":
            found.extend(_find_tables_in_blocks(b["c"]))
        elif t == "Div":
            found.extend(_find_tables_in_blocks(b["c"][1]))
    return found


def _table_passage_text(table: dict) -> str:
    cells = [
        cell["text"]
        for group in ("header", "rows", "footer")
        for row in table.get(group, [])
        for cell in row
        if cell["text"]
    ]
    caption = table.get("caption")
    return " ".join(([caption] if caption else []) + cells)


def _walk_blocks(
    blocks: list,
    chapter_dir: str,
    out: ExtractionResult,
    known_note_ids: set[str],
    align: str | None = None,
    list_level: int | None = None,
    list_style: str | None = None,
    list_start: int | None = None,
) -> None:
    i = 0
    n = len(blocks)
    while i < n:
        block = blocks[i]
        t = block.get("t")
        c = block.get("c")

        if t in ("Para", "Plain"):
            note_id = _plain_note_body_id(block, known_note_ids)
            if not note_id and t == "Para":
                note_id = _para_note_body_id(c)
            if note_id:
                out.raw_notes[note_id] = _all_text(c)
                i += 1
                continue
            img = _para_is_single_image(c)
            if img is not None:
                image = _image_from_node(img, chapter_dir)
                i += 1 + _maybe_absorb_caption(image, blocks, i, out)
                continue
            walker = _InlineWalker(chapter_dir)
            walker.walk_list(c)
            text, marks = walker.result()
            if text:
                out.passages.append(ExtractedPassage(
                    type="listItem" if list_style else "paragraph", text=text, marks=marks, align=align,
                    list_level=list_level, list_style=list_style, list_start=list_start,
                ))
            i += 1

        elif t == "Header":
            level, _attr, inlines = c
            walker = _InlineWalker(chapter_dir)
            walker.walk_list(inlines)
            text, marks = walker.result()
            if text:
                out.passages.append(
                    ExtractedPassage(type="heading", text=text, marks=marks, level=level, align=align)
                )
            i += 1

        elif t == "BlockQuote":
            walker = _InlineWalker(chapter_dir)
            _walk_inline_from_blocks(c, walker)
            text, marks = walker.result()
            if text:
                out.passages.append(ExtractedPassage(type="blockquote", text=text, marks=marks, align=align))
            # Tables nested inside the quote aren't inline-flattenable —
            # surface each as its own structured passage after the quote text
            # instead of silently dropping it.
            for nested in _find_tables_in_blocks(c):
                table = _table_from_block(nested["c"])
                out.passages.append(
                    ExtractedPassage(type="table", text=_table_passage_text(table), table=table)
                )
            i += 1

        elif t == "Figure":
            image = _extract_image_from_figure(block, chapter_dir)
            if image is not None:
                i += 1 + _maybe_absorb_caption(image, blocks, i, out)
                continue
            _walk_blocks(c[2], chapter_dir, out, known_note_ids, align, list_level, list_style, list_start)
            i += 1

        elif t == "Div":
            attr, inner_blocks = c
            if _attr_is_note_body(attr) and not _has_nested_note_body(inner_blocks, known_note_ids):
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
            _walk_blocks(inner_blocks, chapter_dir, out, known_note_ids, _attr_alignment(attr) or align, list_level, list_style, list_start)
            i += 1

        elif t == "OrderedList":
            attrs, items = c
            start = attrs[0] if attrs[0] != 1 else None
            _walk_list_items(items, chapter_dir, out, known_note_ids, (list_level or 0) + 1, "ordered", start)
            i += 1

        elif t == "BulletList":
            _walk_list_items(c, chapter_dir, out, known_note_ids, (list_level or 0) + 1, "unordered")
            i += 1

        elif t == "CodeBlock":
            attr, code = c
            classes = attr[1]
            language = next(
                (name.removeprefix("language-") for name in classes if name.startswith("language-")),
                next((name for name in classes if name not in ("sourceCode",)), None),
            )
            out.passages.append(ExtractedPassage(type="code", text=code, language=language))
            i += 1

        elif t == "HorizontalRule":
            out.passages.append(ExtractedPassage(type="horizontalRule", text=""))
            i += 1

        elif t == "Table":
            if _table_attr_is_presentation(c[0]):
                # Layout table: its cells are ordinary reading content that a
                # designer arranged in a grid — walk them as normal blocks.
                for group_rows in _iter_table_cell_blocks(c):
                    _walk_blocks(group_rows, chapter_dir, out, known_note_ids, align, list_level, list_style, list_start)
                i += 1
                continue
            table = _table_from_block(c)
            _absorb_preceding_caption(out, table)
            out.passages.append(
                ExtractedPassage(type="table", text=_table_passage_text(table), table=table)
            )
            i += 1

        elif t == "DefinitionList":
            definitions = [
                {"term": _all_text(term), "definitions": [_all_text(blocks) for blocks in entries]}
                for term, entries in c
            ]
            text = " ".join(
                f"{entry['term']} {' '.join(entry['definitions'])}".strip() for entry in definitions
            )
            out.passages.append(ExtractedPassage(type="definitionList", text=text, definitions=definitions))
            i += 1

        else:
            # Tables, definition lists and line blocks still need a dedicated
            # structured representation; never pretend their flattened text
            # is ordinary prose.
            i += 1


def extract_passages(
    body_html: bytes | str,
    chapter_dir: str = "",
    style_classes: StyleClasses | None = None,
) -> ExtractionResult:
    doc, known_note_ids = _convert_to_pandoc_ast(body_html, style_classes)
    out = ExtractionResult()
    _walk_blocks(doc.get("blocks", []), chapter_dir, out, known_note_ids)
    return out
