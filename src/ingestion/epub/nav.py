"""Resolves the book's real content structure from the two standards-based
mechanisms EPUB actually provides for it, instead of guessing structure from
spine-item content:

- The nav document's `<nav epub:type="toc">` (or NCX `navMap` fallback) is
  parsed into a genuine arbitrary-depth tree (`TocNode`) mirroring however
  deeply the source book actually nests — not flattened to a fixed
  Part>Chapter shape. A node's own `href`/`title` and its `children` are
  independent: "Part One: The Bolshevik" can have both its own spine page
  and nested chapters, which is exactly what real books do.
- `<nav epub:type="landmarks">` (EPUB3) or `<guide><reference>` (EPUB2,
  parsed in opf.py since it lives in the OPF, merged in here) classifies
  specific spine hrefs as front/body/back matter. Only items the source book
  actually classifies get a kind other than "unknown" — nothing here infers
  a title or a kind by reading a page's own body content, which was the
  mechanism producing nonsense chapter titles like a Table-of-Contents
  page's own listing text ("Chapter 9") being mistaken for its title.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field

from lxml import html

from ._html import clean_text, strip_fragment
from .opf import ManifestItem


@dataclass
class TocNode:
    title: str | None
    href: str | None  # None for a pure grouping node with no spine page of its own
    children: list["TocNode"] = field(default_factory=list)


# EPUB3 landmarks epub:type values / EPUB2 guide reference "type" values that
# unambiguously mean front or back matter. "text" (EPUB2 guide's "begin
# reading here" pointer) is deliberately excluded — it marks a *reading
# start position*, not "this one page is body matter" (it commonly points at
# a title page, which isn't body matter at all).
_FRONT_TYPES = {
    "cover", "titlepage", "toc", "loi", "lot", "preface", "foreword",
    "acknowledgements", "dedication", "epigraph", "copyright-page",
    "halftitlepage", "landmarks",
}
_BACK_TYPES = {
    "bibliography", "glossary", "index", "appendix", "colophon",
    "backmatter", "notes",
}
_BODY_TYPES = {"bodymatter"}


def classify_kind(raw_type: str | None) -> str:
    if not raw_type:
        return "unknown"
    t = raw_type.lower()
    if t in _BODY_TYPES:
        return "body"
    if t in _FRONT_TYPES:
        return "front"
    if t in _BACK_TYPES:
        return "back"
    return "unknown"


def _parse_ol(ol) -> list[TocNode]:
    nodes: list[TocNode] = []
    for li in ol.findall("li"):
        link = li.find(".//a[@href]")
        nested_ol = li.find("ol")
        if link is not None:
            title = clean_text(link) or None
            href = strip_fragment(link.get("href", "")) or None
        else:
            span = li.find("span")
            title = clean_text(span) or None
            href = None
        children = _parse_ol(nested_ol) if nested_ol is not None else []
        if title or href or children:
            nodes.append(TocNode(title=title, href=href, children=children))
    return nodes


def _parse_navpoints(navpoints) -> list[TocNode]:
    nodes: list[TocNode] = []
    for np in navpoints:
        content = np.find("content")
        label = np.find("navlabel")
        href = strip_fragment(content.get("src", "")) if content is not None else None
        text_el = label.find("text") if label is not None else None
        title = clean_text(text_el) or None
        children = _parse_navpoints(np.findall("navpoint"))
        if title or href or children:
            nodes.append(TocNode(title=title, href=href, children=children))
    return nodes


def _find_nav_by_type(root, epub_type: str):
    return next((n for n in root.findall(".//nav") if n.get("epub:type") == epub_type), None)


def _read_optional(zip_file: zipfile.ZipFile, path: str) -> bytes | None:
    try:
        return zip_file.read(path)
    except KeyError:
        return None


def parse_toc_tree(
    zip_file: zipfile.ZipFile, manifest: dict[str, ManifestItem], opf_dir: str
) -> list[TocNode]:
    nav_item = next(
        (m for m in manifest.values() if m.properties and "nav" in m.properties), None
    )
    if nav_item is not None:
        xml = _read_optional(zip_file, opf_dir + nav_item.href)
        if xml:
            root = html.fromstring(xml)
            matched = _find_nav_by_type(root, "toc")
            toc_nav = matched if matched is not None else next(iter(root.findall(".//nav")), None)
            ol = toc_nav.find("ol") if toc_nav is not None else None
            if ol is not None:
                tree = _parse_ol(ol)
                if tree:
                    return tree

    ncx_item = next(
        (m for m in manifest.values() if m.media_type == "application/x-dtbncx+xml"), None
    )
    if ncx_item is not None:
        xml = _read_optional(zip_file, opf_dir + ncx_item.href)
        if xml:
            root = html.fromstring(xml)
            nav_map = root.find(".//navmap")
            if nav_map is not None:
                return _parse_navpoints(nav_map.findall("navpoint"))

    return []


def parse_landmarks(
    zip_file: zipfile.ZipFile, manifest: dict[str, ManifestItem], opf_dir: str
) -> dict[str, str]:
    """href (fragment-stripped) -> raw landmark type string, from EPUB3
    `<nav epub:type="landmarks">`. Empty if the book has none (common —
    landmarks is best-effort, not universal; opf.py's <guide> parse is the
    EPUB2 equivalent, merged with this in pipeline.py)."""
    nav_item = next(
        (m for m in manifest.values() if m.properties and "nav" in m.properties), None
    )
    if nav_item is None:
        return {}
    xml = _read_optional(zip_file, opf_dir + nav_item.href)
    if not xml:
        return {}

    root = html.fromstring(xml)
    landmarks_nav = _find_nav_by_type(root, "landmarks")
    ol = landmarks_nav.find("ol") if landmarks_nav is not None else None
    if ol is None:
        return {}

    result: dict[str, str] = {}
    for li in ol.findall("li"):
        link = li.find(".//a[@href]")
        if link is None:
            continue
        epub_type = (link.get("epub:type") or "").lower()
        href = strip_fragment(link.get("href", ""))
        if href and epub_type:
            result[href] = epub_type
    return result
