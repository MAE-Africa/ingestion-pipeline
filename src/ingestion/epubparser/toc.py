"""TOC tree (EPUB3 nav document, NCX fallback) and section-kind
classification (EPUB3 landmarks merged over the EPUB2 guide).

Fixes the two legacy failure classes the user hit directly:

- `TocEntry` keeps the **fragment**. A TOC that addresses sub-locations
  inside one XHTML file (`big.xhtml#c4`) stays addressable, so the section
  assembler can split the file instead of re-parsing it once per entry
  (which duplicated whole chapters 31x in real books).
- List items are parsed with **direct-child scoping**: a grouping
  `<li><span>Part One</span><ol>...</ol></li>` yields its own label with
  href=None and real children — the legacy descendant search stole the
  first chapter's title and href for the Part node.
"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass, field

from lxml import etree

from . import _paths
from ._dom import clean_text, is_element, parse_document
from .package import PackageDoc

_XML_PARSER = etree.XMLParser(recover=True, resolve_entities=False)
_LIST_TAGS = ("ol", "ul")

_BODY_TOKENS = {"bodymatter", "text", "chapter", "part", "division", "volume"}
_FRONT_TOKENS = {
    "cover", "cover-page", "titlepage", "title-page", "halftitlepage", "half-title-page",
    "halftitle", "frontmatter", "toc", "preface", "foreword", "introduction",
    "prologue", "dedication", "epigraph", "acknowledgments", "acknowledgements",
    "copyright-page", "copyright", "imprint", "contributors", "other-credits", "landmarks",
}
_BACK_TOKENS = {
    "backmatter", "afterword", "epilogue", "conclusion", "appendix", "bibliography",
    "glossary", "index", "endnotes", "footnotes", "rearnotes", "notes", "colophon",
}


@dataclass
class TocEntry:
    title: str | None
    path: str | None  # normalized zip path; None for a pure grouping node
    fragment: str | None = None
    children: list["TocEntry"] = field(default_factory=list)


def classify_kind(raw: str | None) -> str:
    """Token-set membership over the whole epub:type/guide-type value, so
    multi-valued forms ("frontmatter titlepage") and both EPUB2/EPUB3
    spellings classify correctly."""
    if not raw:
        return "unknown"
    tokens = set(raw.lower().split())
    if tokens & _BODY_TOKENS:
        return "body"
    if tokens & _FRONT_TOKENS:
        return "front"
    if tokens & _BACK_TOKENS:
        return "back"
    return "unknown"


def _tokens(el, name: str) -> set[str]:
    return set((el.get(name) or "").lower().split())


def _nav_elements(root):
    return [el for el in root.iter("nav") if is_element(el)]


def _find_nav(root, epub_type: str, role: str):
    for nav in _nav_elements(root):
        if epub_type in _tokens(nav, "epub:type") or role in _tokens(nav, "role"):
            return nav
    return None


def _find_toc_nav(root):
    nav = _find_nav(root, "toc", "doc-toc")
    if nav is not None:
        return nav
    # Fallback: a nav that actually looks like a TOC (contains a list of
    # links) — never blindly the first <nav>, which may be a page-list.
    for candidate in _nav_elements(root):
        types = _tokens(candidate, "epub:type") | _tokens(candidate, "role")
        if types & {"landmarks", "page-list", "doc-pagelist", "doc-landmarks"}:
            continue
        has_list = _first_list(candidate) is not None
        if has_list and candidate.find(".//a[@href]") is not None:
            return candidate
    return None


def _first_list(el):
    for tag in _LIST_TAGS:
        found = el.find(f".//{tag}")
        if found is not None:
            return found
    return None


def _direct_label(li):
    """The entry's own `<a href>`: searched among the li's direct children
    and their descendants, but never inside a nested list (that subtree
    belongs to the children)."""

    def search(el):
        for child in el:
            if not is_element(child) or child.tag in _LIST_TAGS:
                continue
            if child.tag == "a" and child.get("href"):
                return child
            found = search(child)
            if found is not None:
                return found
        return None

    return search(li)


def _own_text(li) -> str:
    """li text excluding nested list subtrees — the label of a grouping node
    marked up as bare text or a <span>."""
    parts: list[str] = []

    def visit(el) -> None:
        if el.text:
            parts.append(el.text)
        for child in el:
            if is_element(child) and child.tag not in _LIST_TAGS:
                visit(child)
            if child.tail:
                parts.append(child.tail)

    visit(li)
    return " ".join("".join(parts).split())


def _parse_nav_list(list_el, base_dir: str, self_path: str) -> list[TocEntry]:
    entries: list[TocEntry] = []
    for li in (c for c in list_el if is_element(c) and c.tag == "li"):
        label = _direct_label(li)
        path = fragment = None
        if label is not None:
            path, fragment = _paths.resolve(base_dir, label.get("href"))
            if path == "":  # fragment-only href targets the nav doc itself
                path = self_path
        title = clean_text(label) if label is not None else _own_text(li)
        children: list[TocEntry] = []
        for nested in (c for c in li if is_element(c) and c.tag in _LIST_TAGS):
            children.extend(_parse_nav_list(nested, base_dir, self_path))
        if not title and path is None and not children:
            continue
        entries.append(TocEntry(title=title or None, path=path, fragment=fragment, children=children))
    return entries


def _local(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _ncx_points(parent):
    return [c for c in parent if isinstance(c.tag, str) and _local(c) == "navPoint"]


def _order_siblings(points) -> list:
    orders = [p.get("playOrder") for p in points]
    try:
        keys = [int(o) for o in orders]
    except (TypeError, ValueError):
        return points
    if len(set(keys)) != len(keys):
        return points
    return [p for _k, p in sorted(zip(keys, points), key=lambda kv: kv[0])]


def _parse_navpoint(np, base_dir: str) -> TocEntry:
    title = None
    path = fragment = None
    for child in np:
        if not isinstance(child.tag, str):
            continue
        local = _local(child)
        if local == "navLabel" and title is None:
            title = " ".join("".join(child.itertext()).split()) or None
        elif local == "content" and path is None:
            src = child.get("src")
            if src:
                path, fragment = _paths.resolve(base_dir, src)
    children = [_parse_navpoint(c, base_dir) for c in _order_siblings(_ncx_points(np))]
    return TocEntry(title=title, path=path or None, fragment=fragment, children=children)


def _parse_ncx(data: bytes, base_dir: str) -> list[TocEntry]:
    root = etree.fromstring(data, parser=_XML_PARSER)
    if root is None:
        return []
    nav_map = next((el for el in root.iter() if isinstance(el.tag, str) and _local(el) == "navMap"), None)
    if nav_map is None:
        return []
    return [_parse_navpoint(np, base_dir) for np in _order_siblings(_ncx_points(nav_map))]


def parse_toc(zip_file: zipfile.ZipFile, pkg: PackageDoc) -> list[TocEntry]:
    if pkg.nav_path:
        try:
            data = zip_file.read(pkg.nav_path)
        except KeyError:
            data = None
        if data is not None:
            root = parse_document(data)
            nav = _find_toc_nav(root)
            if nav is not None:
                list_el = _first_list(nav)
                if list_el is not None:
                    entries = _parse_nav_list(list_el, _paths.dir_of(pkg.nav_path), pkg.nav_path)
                    if entries:
                        return entries
    if pkg.ncx_path:
        try:
            data = zip_file.read(pkg.ncx_path)
        except KeyError:
            return []
        return _parse_ncx(data, _paths.dir_of(pkg.ncx_path))
    return []


def parse_kinds(zip_file: zipfile.ZipFile, pkg: PackageDoc) -> dict[str, str]:
    """path -> raw structural type. EPUB2 guide first, EPUB3 landmarks
    merged over it (landmarks win where both cover a file)."""
    kinds: dict[str, str] = dict(pkg.guide)
    if pkg.nav_path:
        try:
            data = zip_file.read(pkg.nav_path)
        except KeyError:
            return kinds
        root = parse_document(data)
        landmarks = _find_nav(root, "landmarks", "doc-landmarks")
        if landmarks is not None:
            base_dir = _paths.dir_of(pkg.nav_path)
            for a in landmarks.iter("a"):
                if not is_element(a) or not a.get("href") or not a.get("epub:type"):
                    continue
                path, _fragment = _paths.resolve(base_dir, a.get("href"))
                if path == "":
                    path = pkg.nav_path
                if path:
                    kinds[path] = a.get("epub:type").strip()
    return kinds
