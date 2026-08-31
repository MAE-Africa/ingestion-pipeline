"""container.xml + OPF package document: metadata, manifest, spine, guide,
cover — with every href normalized (see _paths) and every XML lookup done by
*local name*, so namespace-prefix games (`opf:`, `dc:`, or none at all)
never break parsing. Parsed with lxml.etree in recovery mode: a malformed
OPF degrades gracefully instead of failing the whole book.
"""

from __future__ import annotations

import datetime
import re
import zipfile
from dataclasses import dataclass, field

from lxml import etree

from . import _paths

_XML_PARSER = etree.XMLParser(recover=True, resolve_entities=False)
_OPF_MIME = "application/oebps-package+xml"
_CONTENT_MIMES = ("application/xhtml+xml", "text/html")
_IMAGE_MIME = re.compile(r"^image/")
_YEAR = re.compile(r"\b(1[0-9]{3}|20[0-9]{2})\b")
_PAGES = re.compile(r"(\d+)\s*p(ages)?\b", re.I)


def _local(el) -> str:
    return etree.QName(el).localname if isinstance(el.tag, str) else ""


def _attr(el, name: str) -> str | None:
    """Attribute lookup by local name — matches `role`, `opf:role`, and
    `{http://...}role` alike."""
    for key, value in el.attrib.items():
        if key == name or key.endswith("}" + name):
            return value
    return None


def _text(el) -> str:
    return " ".join("".join(el.itertext()).split())


def _children(el, name: str):
    return [c for c in el if isinstance(c.tag, str) and _local(c) == name]


def _find_all(root, name: str):
    return [el for el in root.iter() if isinstance(el.tag, str) and _local(el) == name]


@dataclass
class ManifestItem:
    id: str
    path: str  # normalized zip-internal path
    media_type: str
    properties: frozenset[str] = frozenset()


@dataclass
class SpineRef:
    item: ManifestItem
    linear: bool = True


@dataclass
class PackageDoc:
    opf_dir: str
    title: str
    authors: list[str]
    description: str
    language: str
    published_year: int | None
    page_count_hint: int | None
    manifest: dict[str, ManifestItem]  # by manifest id
    by_path: dict[str, ManifestItem]  # by normalized zip path
    spine: list[SpineRef]
    guide: dict[str, str] = field(default_factory=dict)  # path -> raw type
    cover_path: str | None = None
    nav_path: str | None = None
    ncx_path: str | None = None

    @property
    def css_paths(self) -> list[str]:
        return [i.path for i in self.manifest.values() if i.media_type == "text/css"]

    def spine_content(self, include_nonlinear: bool = False) -> list[ManifestItem]:
        """Reading-order content documents: parseable media types, nav doc
        excluded, `linear="no"` excluded unless asked for, duplicate spine
        refs to one file collapsed to the first."""
        seen: set[str] = set()
        result: list[ManifestItem] = []
        for ref in self.spine:
            item = ref.item
            if not ref.linear and not include_nonlinear:
                continue
            if item.media_type not in _CONTENT_MIMES:
                continue
            if "nav" in item.properties:
                continue
            if item.path in seen:
                continue
            seen.add(item.path)
            result.append(item)
        return result


def read_container(zip_file: zipfile.ZipFile) -> str:
    try:
        data = zip_file.read("META-INF/container.xml")
    except KeyError as e:
        raise ValueError("Not a valid EPUB: missing META-INF/container.xml") from e
    root = etree.fromstring(data, parser=_XML_PARSER)
    if root is None:
        raise ValueError("Not a valid EPUB: unparseable container.xml")
    rootfiles = _find_all(root, "rootfile")
    # Prefer an explicitly OPF-typed rootfile (multi-rendition EPUBs may list
    # others first); fall back to the first entry.
    chosen = next(
        (r for r in rootfiles if (r.get("media-type") or "") == _OPF_MIME),
        rootfiles[0] if rootfiles else None,
    )
    full_path = chosen.get("full-path") if chosen is not None else None
    if not full_path:
        raise ValueError("Not a valid EPUB: container.xml declares no OPF rootfile")
    return _paths.normalize(full_path)


def _refinements(metadata_el) -> dict[str, dict[str, str]]:
    """EPUB3 `<meta refines="#id" property="p">v</meta>` -> {id: {p: v}}."""
    refined: dict[str, dict[str, str]] = {}
    for meta in _children(metadata_el, "meta"):
        target = (meta.get("refines") or "").lstrip("#")
        prop = meta.get("property")
        if target and prop:
            refined.setdefault(target, {})[prop.strip()] = _text(meta)
    return refined


def _pick_title(metadata_el, refined: dict[str, dict[str, str]]) -> str:
    titles = _children(metadata_el, "title")
    if not titles:
        return ""
    for el in titles:
        el_id = el.get("id")
        if el_id and refined.get(el_id, {}).get("title-type") == "main":
            return _text(el)
    return _text(titles[0])


def _pick_authors(metadata_el, refined: dict[str, dict[str, str]]) -> list[str]:
    creators = []
    any_role_known = False
    for el in _children(metadata_el, "creator"):
        role = (_attr(el, "role") or "").strip().lower()
        el_id = el.get("id")
        if not role and el_id:
            role = refined.get(el_id, {}).get("role", "").strip().lower()
        seq = refined.get(el_id, {}).get("display-seq") if el_id else None
        try:
            seq_key = int(seq) if seq else None
        except ValueError:
            seq_key = None
        if role:
            any_role_known = True
        creators.append((seq_key, role, _text(el)))
    if any_role_known:
        # Editors/translators/illustrators are creators too but not authors.
        creators = [c for c in creators if c[1] in ("aut", "")] or creators
    creators.sort(key=lambda c: (c[0] is None, c[0]))
    seen: set[str] = set()
    authors = []
    for _seq, _role, name in creators:
        if name and name not in seen:
            seen.add(name)
            authors.append(name)
    return authors


def _pick_year(metadata_el) -> int | None:
    """Prefer publication-event dates; never trust a modification date.
    Fallback: the earliest plausible year across all dc:date values — the
    original publication predates any conversion/modification stamp."""
    dates = _children(metadata_el, "date")
    current = datetime.date.today().year
    preferred: list[int] = []
    others: list[int] = []
    for el in dates:
        event = (_attr(el, "event") or "").strip().lower()
        m = _YEAR.search(_text(el))
        if not m:
            continue
        year = int(m.group(0))
        if year > current + 1:
            continue
        if event in ("original-publication", "publication"):
            preferred.append(year)
        elif event in ("modification", "creation", "conversion"):
            continue
        else:
            others.append(year)
    if preferred:
        return min(preferred)
    return min(others) if others else None


def _pick_cover(
    metadata_el, manifest: dict[str, ManifestItem]
) -> str | None:
    for item in manifest.values():
        if "cover-image" in item.properties:
            return item.path
    for meta in _children(metadata_el, "meta"):
        if (meta.get("name") or "").strip().lower() == "cover":
            content = (meta.get("content") or "").strip()
            if content in manifest:
                return manifest[content].path
            # Some books put the href, not the manifest id, in content.
            by_path = next(
                (i.path for i in manifest.values() if i.path.endswith(content)), None
            )
            if by_path:
                return by_path
    images = [i for i in manifest.values() if _IMAGE_MIME.match(i.media_type)]
    for item in images:
        if item.id.lower() == "cover" or "cover" in item.path.rsplit("/", 1)[-1].lower():
            return item.path
    return None


def parse_package(zip_file: zipfile.ZipFile) -> PackageDoc:
    opf_path = read_container(zip_file)
    try:
        data = zip_file.read(opf_path)
    except KeyError as e:
        raise ValueError(f"container.xml points at missing OPF: {opf_path}") from e
    root = etree.fromstring(data, parser=_XML_PARSER)
    if root is None:
        raise ValueError(f"Unparseable OPF package document: {opf_path}")
    opf_dir = _paths.dir_of(opf_path)

    manifest: dict[str, ManifestItem] = {}
    by_path: dict[str, ManifestItem] = {}
    manifest_el = next(iter(_find_all(root, "manifest")), None)
    for item_el in _children(manifest_el, "item") if manifest_el is not None else []:
        item_id, href = item_el.get("id"), item_el.get("href")
        if not item_id or not href or _paths.is_external(href):
            continue
        path, _fragment = _paths.resolve(opf_dir, href)
        item = ManifestItem(
            id=item_id,
            path=path or "",
            media_type=(item_el.get("media-type") or "").strip(),
            properties=frozenset((item_el.get("properties") or "").lower().split()),
        )
        manifest[item_id] = item
        by_path.setdefault(item.path, item)

    spine: list[SpineRef] = []
    ncx_id = None
    spine_el = next(iter(_find_all(root, "spine")), None)
    if spine_el is not None:
        ncx_id = spine_el.get("toc")
        for itemref in _children(spine_el, "itemref"):
            item = manifest.get(itemref.get("idref") or "")
            if item is not None:
                spine.append(SpineRef(item=item, linear=(itemref.get("linear") or "").lower() != "no"))

    guide: dict[str, str] = {}
    guide_el = next(iter(_find_all(root, "guide")), None)
    for ref in _children(guide_el, "reference") if guide_el is not None else []:
        href, ref_type = ref.get("href"), ref.get("type")
        if not href or not ref_type or _paths.is_external(href):
            continue
        path, _fragment = _paths.resolve(opf_dir, href)
        if path:
            guide.setdefault(path, ref_type.strip())

    metadata_el = next(iter(_find_all(root, "metadata")), None)
    if metadata_el is None:
        title, authors, description, language, year, pages = "", [], "", "", None, None
        cover_path = _pick_cover(etree.Element("metadata"), manifest)
    else:
        refined = _refinements(metadata_el)
        title = _pick_title(metadata_el, refined)
        authors = _pick_authors(metadata_el, refined)
        descriptions = _children(metadata_el, "description")
        description = _text(descriptions[0]) if descriptions else ""
        languages = _children(metadata_el, "language")
        language = _text(languages[0]) if languages else ""
        year = _pick_year(metadata_el)
        pages = None
        for el in _children(metadata_el, "format"):
            m = _PAGES.search(_text(el))
            if m:
                pages = int(m.group(1))
                break
        cover_path = _pick_cover(metadata_el, manifest)

    nav_path = next((i.path for i in manifest.values() if "nav" in i.properties), None)
    ncx_path = None
    if ncx_id and ncx_id in manifest:
        ncx_path = manifest[ncx_id].path
    if ncx_path is None:
        ncx_path = next(
            (i.path for i in manifest.values() if i.media_type == "application/x-dtbncx+xml"),
            None,
        )

    return PackageDoc(
        opf_dir=opf_dir,
        title=title,
        authors=authors,
        description=description,
        language=language,
        published_year=year,
        page_count_hint=pages,
        manifest=manifest,
        by_path=by_path,
        spine=spine,
        guide=guide,
        cover_path=cover_path,
        nav_path=nav_path,
        ncx_path=ncx_path,
    )
