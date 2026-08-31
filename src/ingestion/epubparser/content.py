"""One content document -> structured passages, in a single DOM walk.

The whole point of the rewrite: html5lib parses the file once with
browser-grade recovery, and this module owns the entire DOM->Passage
mapping, so every attribute (id, class, epub:type, role, style) is visible
at every node — no intermediate representation discards anything.

Besides passages, the walk produces two side tables the assembler needs:

- `anchors`: element id -> passage index. This is what makes TOC fragments
  (`chapter.xhtml#sec2-1`) resolvable, so one physical file can be split
  into sections instead of being duplicated per TOC entry.
- `notes`: element id -> note body text, file-scoped. Footnote/endnote
  bodies are harvested out of the reading flow here and resolved into
  Note objects later (notes.py).

Domain rules ported from the legacy extractor (and pinned by the test
suite): note-ref/note-body vocabularies, single-image paragraphs with
sibling caption divs, "Table N" caption-label absorption, all-bold header
row promotion, layout-table flattening, NBSP cell padding cleanup,
CSS-class emphasis (css.py), explicit text alignment.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from . import _paths
from ._dom import clean_text, is_element, parse_document
from .css import StyleClasses

BLOCK_TAGS = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "div", "section", "article", "aside",
    "blockquote", "ul", "ol", "li", "table", "figure", "figcaption", "pre", "hr",
    "dl", "dt", "dd", "nav", "header", "footer", "main", "center", "address",
    "details", "summary", "fieldset", "form", "svg",
}
_SKIP_TAGS = {"script", "style", "template", "noscript", "head", "title", "meta", "link", "base"}
_HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_EM_TAGS = {"i", "em", "cite", "var", "dfn"}
_STRONG_TAGS = {"b", "strong"}
_CODE_TAGS = {"code", "kbd", "samp", "tt"}

NOTE_BODY_HINTS = ("footnote", "endnote", "rearnote", "note")
_NOTE_REF_MARKERS = ("noteref", "footnoteref", "endnoteref", "fnref")
_NOTE_BODY_TYPES = {"footnote", "endnote", "rearnote", "note"}
CAPTION_HINT = "caption"
_ALIGNMENT_VALUES = ("left", "center", "right", "justify")

_FONT_WEIGHT_NUM = re.compile(r"font-weight:\s*[6-9]00")
# A bare "Table 3.1" / "Table A-2" / "Table XI" label paragraph, and the
# one-paragraph labeled caption form ("Table 3.1. Introduction of ...").
_TABLE_LABEL = re.compile(r"^table\s+[a-z0-9]{1,4}([.\-–][a-z0-9]{1,4})*\s*$", re.IGNORECASE)
_TABLE_LABELED_CAPTION = re.compile(r"^table\s+[a-z0-9]{1,4}([.\-–][a-z0-9]{1,4})*[\s.:–—-]+\S", re.IGNORECASE)
_MAX_CAPTION_LEN = 160


@dataclass
class Mark:
    start: int
    end: int
    kind: str  # em|strong|underline|strike|code|sub|sup|link|note
    note_target: tuple[str, str | None] | None = None  # (path, fragment) pre-resolution
    link_target: tuple[str, str | None] | None = None  # internal link (path, fragment)
    href: str | None = None  # external URL
    note_id: str | None = None  # filled by notes.resolve
    section_id: str | None = None  # filled by document assembly
    fragment_id: str | None = None
    internal: bool = False


@dataclass
class Passage:
    type: str
    text: str
    marks: list[Mark] = field(default_factory=list)
    level: int | None = None
    src: str | None = None  # image passages: normalized zip path until publish rewrites it
    caption: str | None = None
    align: str | None = None
    list_level: int | None = None
    list_style: str | None = None
    list_start: int | None = None
    language: str | None = None
    table: dict | None = None
    definitions: list[dict] | None = None


@dataclass
class FileContent:
    path: str
    passages: list[Passage] = field(default_factory=list)
    anchors: dict[str, int] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)  # element id -> body text


def _tag(el) -> str:
    """Local tag name — html5lib namespaces foreign content (SVG/MathML)
    even with namespaceHTMLElements=False, so `{http://...svg}image` must
    still dispatch as `image`."""
    t = el.tag
    return t.rpartition("}")[2] if isinstance(t, str) else ""


def _style_of(el) -> str:
    return (el.get("style") or "").lower().replace(" ", "")


def _classes_of(el) -> set[str]:
    return set((el.get("class") or "").split())


def _tokens(el, name: str) -> set[str]:
    return set((el.get(name) or "").lower().split())


def _combined_hints(el) -> str:
    return f"{(el.get('epub:type') or '').lower()} {(el.get('class') or '').lower()}"


def _is_note_ref_el(el) -> bool:
    combined = _combined_hints(el)
    if any(marker in combined for marker in _NOTE_REF_MARKERS):
        return True
    return "doc-noteref" in _tokens(el, "role")


def _is_note_body_el(el) -> bool:
    if _is_note_ref_el(el):
        return False
    if _tokens(el, "epub:type") & _NOTE_BODY_TYPES:
        return True
    if "doc-footnote" in _tokens(el, "role") or "doc-endnote" in _tokens(el, "role"):
        return True
    class_str = (el.get("class") or "").lower()
    return any(hint in class_str for hint in NOTE_BODY_HINTS)


def _has_nested_note_body(el) -> bool:
    for child in el:
        if not is_element(child):
            continue
        if _is_note_body_el(child) or _has_nested_note_body(child):
            return True
    return False


def _is_caption_el(el) -> bool:
    return CAPTION_HINT in _combined_hints(el)


def _is_hidden(el) -> bool:
    if el.get("hidden") is not None or el.get("aria-hidden") == "true":
        return True
    return "display:none" in _style_of(el)


def _is_pagebreak(el) -> bool:
    return "pagebreak" in _tokens(el, "epub:type") or "doc-pagebreak" in _tokens(el, "role")


def _explicit_align(el) -> str | None:
    if el.tag == "center":
        return "center"
    style = _style_of(el)
    align = next((v for v in _ALIGNMENT_VALUES if f"text-align:{v}" in style), None)
    if align:
        return align
    attr = (el.get("align") or "").lower()
    return attr if attr in _ALIGNMENT_VALUES else None


def _span_emphasis(el, styles: StyleClasses) -> tuple[bool, bool]:
    style = _style_of(el)
    italic = "font-style:italic" in style or "font-style:oblique" in style
    bold = "font-weight:bold" in style or bool(_FONT_WEIGHT_NUM.search(style))
    classes = _classes_of(el)
    italic = italic or bool(classes & styles.italic)
    bold = bold or bool(classes & styles.bold)
    return italic, bold


def _has_block_children(el) -> bool:
    return any(is_element(c) and _tag(c) in BLOCK_TAGS for c in el)


def _int_attr(el, name: str, default: int = 1) -> int:
    try:
        return max(1, int(el.get(name)))
    except (TypeError, ValueError):
        return default


class _InlineWalker:
    """Accumulates plain text and (start, end) mark spans from inline
    content. Whitespace runs collapse as text is appended, so mark offsets
    stay consistent with the final string; result() trims the ends and
    rebases marks, exactly like the reader-side extractTextAndMarks."""

    def __init__(self, ctx: "_FileCtx", nbsp_as_space: bool = False) -> None:
        self._ctx = ctx
        self._nbsp = nbsp_as_space
        self._chunks: list[str] = []
        self._length = 0
        self._marks: list[Mark] = []
        self._suppress_link_marks = False

    def _append(self, text: str | None) -> None:
        if not text:
            return
        if self._nbsp:
            text = text.replace("\xa0", " ")
        text = re.sub(r"[ \t\n\r\f\v]+", " ", text)
        if text == " " and (self._length == 0 or (self._chunks and self._chunks[-1].endswith(" "))):
            return
        if text.startswith(" ") and (self._length == 0 or (self._chunks and self._chunks[-1].endswith(" "))):
            text = text[1:]
        if text:
            self._chunks.append(text)
            self._length += len(text)

    def _add_mark(self, start: int, kind: str, **kw) -> None:
        if self._length > start:
            self._marks.append(Mark(start=start, end=self._length, kind=kind, **kw))

    def walk_children(self, el) -> None:
        if el.text:
            self._append(el.text)
        for child in el:
            if is_element(child):
                self.walk(child)
            if child.tail:
                self._append(child.tail)

    def walk(self, el) -> None:
        tag = _tag(el)
        if tag in _SKIP_TAGS or _is_hidden(el):
            return
        if el.get("id"):
            self._ctx.pending_ids.append(el.get("id"))
        if _is_pagebreak(el):
            return  # print page numbers must not leak into prose
        if tag == "br":
            self._append(" ")
            self.walk_children(el)
            return
        if tag == "img":
            self._append(clean_text_of_alt(el))
            return
        start = self._length
        if tag == "a" and el.get("href"):
            self.walk_children(el)
            self._emit_link(el, start)
            return
        if tag == "sup":
            link = _find_link(el)
            if link is not None:
                prev = self._suppress_link_marks
                self._suppress_link_marks = True
                self.walk_children(el)
                self._suppress_link_marks = prev
                self._emit_link(link, start, force_note=True)
            else:
                self.walk_children(el)
                self._add_mark(start, "sup")
            return
        if tag == "span":
            italic, bold = _span_emphasis(el, self._ctx.styles)
            self.walk_children(el)
            if italic:
                self._add_mark(start, "em")
            if bold:
                self._add_mark(start, "strong")
            return
        self.walk_children(el)
        if tag in _EM_TAGS:
            self._add_mark(start, "em")
        elif tag in _STRONG_TAGS:
            self._add_mark(start, "strong")
        elif tag == "u":
            self._add_mark(start, "underline")
        elif tag in ("s", "strike", "del"):
            self._add_mark(start, "strike")
        elif tag == "sub":
            self._add_mark(start, "sub")
        elif tag in _CODE_TAGS:
            self._add_mark(start, "code")

    def _emit_link(self, el, start: int, force_note: bool = False) -> None:
        if self._length <= start:
            return
        if self._suppress_link_marks and not force_note:
            return  # the enclosing <sup> already claimed this link as a note
        href = el.get("href") or ""
        path, fragment = _paths.resolve(self._ctx.base_dir, href)
        if path is None:  # external URL
            self._add_mark(start, "link", href=href)
            return
        if path == "":
            path = self._ctx.path
        if force_note or _is_note_ref_el(el):
            self._add_mark(start, "note", note_target=(path, fragment))
        elif not self._suppress_link_marks:
            self._add_mark(start, "link", link_target=(path, fragment))

    def result(self) -> tuple[str, list[Mark]]:
        text = "".join(self._chunks)
        trimmed = text.strip()
        trim_start = len(text) - len(text.lstrip())
        marks: list[Mark] = []
        for m in self._marks:
            start, end = m.start - trim_start, m.end - trim_start
            if end <= 0 or start >= len(trimmed):
                continue
            marks.append(replace(m, start=max(0, start), end=min(len(trimmed), end)))
        marks.sort(key=lambda m: (m.start, m.end))
        return trimmed, marks


def clean_text_of_alt(img) -> str:
    return " ".join((img.get("alt") or "").split())


def _find_link(el):
    for node in el.iter("a"):
        if is_element(node) and node.get("href"):
            return node
    return None


@dataclass
class _FileCtx:
    path: str
    base_dir: str
    styles: StyleClasses
    out: FileContent
    pending_ids: list[str] = field(default_factory=list)

    def register_ids(self, el) -> None:
        if el.get("id"):
            self.pending_ids.append(el.get("id"))

    def register_subtree_ids(self, el) -> None:
        for node in el.iter():
            if is_element(node) and node.get("id"):
                self.pending_ids.append(node.get("id"))

    def emit(self, passage: Passage) -> None:
        index = len(self.out.passages)
        for pending in self.pending_ids:
            self.out.anchors.setdefault(pending, index)
        self.pending_ids.clear()
        self.out.passages.append(passage)

    def flush_trailing_ids(self) -> None:
        index = len(self.out.passages)
        for pending in self.pending_ids:
            self.out.anchors.setdefault(pending, index)
        self.pending_ids.clear()


@dataclass
class _BlockCtx:
    align: str | None = None
    list_level: int | None = None
    list_style: str | None = None
    list_start: int | None = None
    quote: bool = False

    def with_align(self, align: str | None) -> "_BlockCtx":
        return replace(self, align=align) if align else self


def extract_file(data: bytes | str, path: str, styles: StyleClasses | None = None) -> FileContent:
    """Parse one content document into passages + anchors + note bodies."""
    root = parse_document(data)
    base_styles = styles or StyleClasses()
    inline_css = [s.text for s in root.iter("style") if is_element(s) and s.text]
    file_styles = base_styles.merged_with_inline(inline_css) if inline_css else base_styles
    out = FileContent(path=path)
    ctx = _FileCtx(path=path, base_dir=_paths.dir_of(path), styles=file_styles, out=out)
    body = root.find("body")
    if body is None:
        body = root
    _walk_children(body, ctx, _BlockCtx())
    ctx.flush_trailing_ids()
    return out


# --- Block walking ------------------------------------------------------


def _walk_children(el, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    """Walks an element's children, gathering runs of inline content into
    implicit paragraphs (the anonymous-box rule browsers apply) and
    dispatching block elements. Handles image+caption sibling absorption."""
    children = [c for c in el if is_element(c)]
    run: list = []  # (text, None) leading text handled via run of nodes

    def flush_run() -> None:
        if not run:
            return
        nodes = run[:]
        run.clear()
        _emit_inline_run(nodes, ctx, bctx)

    if el.text and el.text.strip():
        run.append(el.text)
    for child in el:
        if not is_element(child):
            if getattr(child, "tail", None) and child.tail.strip():
                run.append(child.tail)
            continue
        if _tag(child) in _SKIP_TAGS:
            pass
        elif _tag(child) in BLOCK_TAGS:
            flush_run()
            _walk_block(child, ctx, bctx)
        else:
            run.append(child)
        if child.tail and child.tail.strip():
            run.append(child.tail)
    flush_run()


def _emit_inline_run(nodes: list, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    elements = [n for n in nodes if not isinstance(n, str)]
    if len(elements) == 1 and not any(isinstance(n, str) for n in nodes) and _tag(elements[0]) == "img":
        _emit_image(elements[0], ctx, bctx)
        return
    walker = _InlineWalker(ctx)
    for node in nodes:
        if isinstance(node, str):
            walker._append(node)
        else:
            walker.walk(node)
    text, marks = walker.result()
    if text:
        ctx.emit(Passage(type=_run_type(bctx), text=text, marks=marks, align=bctx.align,
                         list_level=bctx.list_level, list_style=bctx.list_style,
                         list_start=bctx.list_start))


def _run_type(bctx: _BlockCtx) -> str:
    if bctx.list_style:
        return "listItem"
    return "blockquote" if bctx.quote else "paragraph"


def _walk_block(el, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    tag = _tag(el)
    if _is_hidden(el):
        return
    ctx.register_ids(el)

    if _is_note_body_el(el) and not _has_nested_note_body(el):
        _harvest_note(el, ctx)
        return

    if tag in _HEADING_TAGS:
        walker = _InlineWalker(ctx)
        walker.walk_children(el)
        text, marks = walker.result()
        if text:
            ctx.emit(Passage(type="heading", text=text, marks=marks,
                             level=_HEADING_TAGS[tag], align=bctx.align))
        return

    if tag == "p":
        _walk_paragraph(el, ctx, bctx)
        return

    if tag == "blockquote":
        _walk_children(el, ctx, replace(bctx, quote=True, align=_explicit_align(el) or bctx.align))
        return

    if tag in ("ul", "ol"):
        _walk_list(el, ctx, bctx)
        return

    if tag == "table":
        _walk_table(el, ctx, bctx)
        return

    if tag == "figure":
        _walk_figure(el, ctx, bctx)
        return

    if tag == "pre":
        _emit_code(el, ctx)
        return

    if tag == "hr":
        ctx.emit(Passage(type="horizontalRule", text=""))
        return

    if tag == "dl":
        _emit_definition_list(el, ctx)
        return

    if tag == "svg":
        _emit_svg_image(el, ctx, bctx)
        return

    if tag == "figcaption":
        return  # handled by _walk_figure; stray ones stay out of the flow

    # div/section/article/aside/nav/center/... — wrapper or leaf
    if _is_caption_el(el) and tag not in ("section", "article"):
        # A caption block not adjacent to any image must not leak into the
        # reading flow as an ordinary paragraph.
        ctx.register_subtree_ids(el)
        return

    align = _explicit_align(el)
    inner = bctx.with_align(align)
    if _has_block_children(el):
        _walk_children(el, ctx, inner)
    else:
        img = _sole_image(el)
        if img is not None:
            _emit_image(img, ctx, inner)
            return
        walker = _InlineWalker(ctx)
        walker.walk_children(el)
        text, marks = walker.result()
        if text:
            ctx.emit(Passage(type=_run_type(inner), text=text, marks=marks, align=inner.align,
                             list_level=inner.list_level, list_style=inner.list_style,
                             list_start=inner.list_start))


def _walk_paragraph(el, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    img = _sole_image(el)
    if img is not None:
        ctx.register_subtree_ids(el)
        _emit_image(img, ctx, bctx.with_align(_explicit_align(el)))
        return
    walker = _InlineWalker(ctx)
    walker.walk_children(el)
    text, marks = walker.result()
    if text:
        ctx.emit(Passage(type=_run_type(bctx), text=text, marks=marks,
                         align=_explicit_align(el) or bctx.align,
                         list_level=bctx.list_level, list_style=bctx.list_style,
                         list_start=bctx.list_start))


def _sole_image(el) -> object | None:
    """The single <img> when the element contains exactly one and no other
    text content (whitespace and wrapper spans/anchors allowed)."""
    imgs = [n for n in el.iter("img") if is_element(n)]
    if len(imgs) != 1:
        return None
    if clean_text(el):
        return None
    return imgs[0]


def _image_src_attr(img) -> str | None:
    if img.get("src"):
        return img.get("src")
    # SVG <image> href may surface as xlink:href, a namespaced key, or href.
    for key, value in img.attrib.items():
        if key == "href" or key.endswith("href"):
            return value
    return None


def _emit_image(img, ctx: _FileCtx, bctx: _BlockCtx, caption: str | None = None) -> None:
    src = _image_src_attr(img)
    path = None
    if src:
        path, _fragment = _paths.resolve(ctx.base_dir, src)
        if path is None:  # external image — keep the URL
            path = src
    ctx.emit(Passage(type="image", text=clean_text_of_alt(img), src=path or None,
                     caption=caption, align=bctx.align))


def _emit_svg_image(el, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    """Cover pages commonly wrap the cover in <svg><image xlink:href>."""
    for node in el.iter():
        if is_element(node) and _tag(node) in ("image", "img"):
            _emit_image(node, ctx, bctx)
            return


def _walk_list(el, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    style = "ordered" if el.tag == "ol" else "unordered"
    level = (bctx.list_level or 0) + 1
    start = _int_attr(el, "start", 1) if el.tag == "ol" else 1
    first = True
    for li in (c for c in el if is_element(c) and c.tag == "li"):
        ctx.register_ids(li)
        if _is_note_body_el(li) and not _has_nested_note_body(li):
            _harvest_note(li, ctx)
            first = False
            continue
        item_ctx = _BlockCtx(align=bctx.align, list_level=level, list_style=style,
                             list_start=start if (first and start != 1) else None,
                             quote=bctx.quote)
        if _has_block_children(li):
            _walk_children(li, ctx, item_ctx)
        else:
            walker = _InlineWalker(ctx)
            walker.walk_children(li)
            text, marks = walker.result()
            if text:
                ctx.emit(Passage(type="listItem", text=text, marks=marks, align=item_ctx.align,
                                 list_level=level, list_style=style,
                                 list_start=item_ctx.list_start))
        first = False


def _emit_code(pre, ctx: _FileCtx) -> None:
    code_el = next((c for c in pre if is_element(c) and c.tag == "code"), None)
    source = code_el if code_el is not None else pre
    classes = _classes_of(source) | _classes_of(pre)
    language = next((c.removeprefix("language-") for c in classes if c.startswith("language-")), None)
    text = "".join(source.itertext()).strip("\n")
    if text.strip():
        ctx.emit(Passage(type="code", text=text, language=language))


def _emit_definition_list(dl, ctx: _FileCtx) -> None:
    definitions: list[dict] = []
    current: dict | None = None
    for child in dl:
        if not is_element(child):
            continue
        ctx.register_ids(child)
        if child.tag == "dt":
            term = clean_text(child)
            current = {"term": term, "definitions": []}
            definitions.append(current)
        elif child.tag == "dd":
            if current is None:
                current = {"term": "", "definitions": []}
                definitions.append(current)
            current["definitions"].append(clean_text(child))
    definitions = [d for d in definitions if d["term"] or any(d["definitions"])]
    if definitions:
        text = " ".join(
            f"{d['term']} {' '.join(d['definitions'])}".strip() for d in definitions
        )
        ctx.emit(Passage(type="definitionList", text=text, definitions=definitions))


def _harvest_note(el, ctx: _FileCtx) -> None:
    body = clean_text(el)
    ids = [el.get("id")] + [
        n.get("id") for n in el.iter() if is_element(n) and n.get("id") and n is not el
    ]
    for note_id in ids:
        if note_id:
            ctx.out.notes.setdefault(note_id, body)
    # Note bodies still anchor TOC fragments/backlinks to their position.
    for note_id in ids:
        if note_id:
            ctx.pending_ids.append(note_id)


def _walk_figure(el, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    caption_el = next((c for c in el.iter("figcaption") if is_element(c)), None)
    caption = clean_text(caption_el) if caption_el is not None else None
    img = next((n for n in el.iter() if is_element(n) and _tag(n) == "img"), None)
    if img is not None:
        ctx.register_subtree_ids(el)
        _emit_image(img, ctx, bctx, caption=caption)
        return
    svg = next((n for n in el.iter() if is_element(n) and _tag(n) == "svg"), None)
    if svg is not None:
        _emit_svg_image(svg, ctx, bctx)
        return
    # A figure with no image (e.g. a figure-wrapped table): walk contents.
    for child in (c for c in el if is_element(c) and c.tag != "figcaption"):
        _walk_block(child, ctx, bctx)


# --- Tables -------------------------------------------------------------


def _walk_table(el, ctx: _FileCtx, bctx: _BlockCtx) -> None:
    if "presentation" in _tokens(el, "role") or "none" in _tokens(el, "role"):
        # Layout table: its cells are ordinary reading content arranged in a
        # grid — walk them as normal blocks.
        for cell in el.iter():
            if is_element(cell) and cell.tag in ("td", "th"):
                _walk_children(cell, ctx, bctx)
        return

    caption_el = next((c for c in el.iter("caption") if is_element(c)), None)
    caption = clean_text(caption_el).replace("\xa0", " ").strip() if caption_el is not None else None

    header: list[list[dict]] = []
    rows: list[list[dict]] = []
    footer: list[list[dict]] = []
    for group, target in (("thead", header), ("tbody", rows), ("tfoot", footer)):
        for section in (c for c in el if is_element(c) and c.tag == group):
            for tr in (r for r in section if is_element(r) and r.tag == "tr"):
                target.append(_table_row(tr, ctx))
    # html5lib normalizes stray <tr> into tbody, but be safe:
    for tr in (r for r in el if is_element(r) and r.tag == "tr"):
        rows.append(_table_row(tr, ctx))

    # A leading all-<th> body row is a header the source didn't wrap in
    # <thead>; so is a first row styled entirely bold/italic (requiring a
    # non-emphasized second row guards all-bold tables).
    if not header and rows:
        first_all_th = rows[0] and all(c.pop("_th", False) for c in rows[0])
        for row in rows:
            for c in row:
                c.pop("_th", None)
        if first_all_th:
            header.append(rows.pop(0))
        elif len(rows) >= 2 and _row_is_emphasized(rows[0]) and not _row_is_emphasized(rows[1]):
            header.append(rows.pop(0))
    else:
        for row_group in (header, rows, footer):
            for row in row_group:
                for c in row:
                    c.pop("_th", None)

    rows = [r for r in rows if r]
    if not rows and not header:
        return

    table: dict = {"rows": rows}
    if caption:
        table["caption"] = caption
    if header:
        table["header"] = header
    if footer:
        table["footer"] = footer
    if not table.get("caption"):
        _absorb_preceding_caption(ctx, table)
    ctx.emit(Passage(type="table", text=_table_text(table), table=table, align=bctx.align))


def _table_row(tr, ctx: _FileCtx) -> list[dict]:
    ctx.register_ids(tr)
    cells: list[dict] = []
    for cell_el in (c for c in tr if is_element(c) and c.tag in ("td", "th")):
        ctx.register_ids(cell_el)
        walker = _InlineWalker(ctx, nbsp_as_space=True)
        walker.walk_children(cell_el)
        text, marks = walker.result()
        cell: dict = {"text": text, "_th": cell_el.tag == "th"}
        if marks:
            cell["marks"] = marks
        align = _explicit_align(cell_el)
        if align:
            cell["align"] = align
        rowspan = _int_attr(cell_el, "rowspan")
        colspan = _int_attr(cell_el, "colspan")
        if rowspan != 1:
            cell["rowspan"] = rowspan
        if colspan != 1:
            cell["colspan"] = colspan
        cells.append(cell)
    return cells


def _row_is_emphasized(row: list[dict]) -> bool:
    saw_text = False
    for cell in row:
        text = cell["text"]
        stripped = re.sub(r"[\s\xa0]", "", text)
        if not stripped:
            continue
        saw_text = True
        covered = [False] * len(text)
        for m in cell.get("marks", []):
            if m.kind in ("em", "strong"):
                for i in range(m.start, min(m.end, len(text))):
                    covered[i] = True
            elif m.kind == "sup":  # footnote markers aren't header content
                for i in range(m.start, min(m.end, len(text))):
                    covered[i] = True
        if any(not covered[i] and not text[i].isspace() and text[i] != "\xa0" for i in range(len(text))):
            return False
    return saw_text


def _absorb_preceding_caption(ctx: _FileCtx, table: dict) -> None:
    """Claims a "Table N" label paragraph (or label + short title pair)
    immediately preceding the table as its caption — the Calibre convention
    for captioned tables that never use <caption>."""
    p = ctx.out.passages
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


def _table_text(table: dict) -> str:
    cells = [
        cell["text"]
        for group in ("header", "rows", "footer")
        for row in table.get(group, [])
        for cell in row
        if cell["text"]
    ]
    caption = table.get("caption")
    return " ".join(([caption] if caption else []) + cells)
