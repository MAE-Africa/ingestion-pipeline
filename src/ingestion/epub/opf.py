"""Parses the OPF package document: metadata, manifest, spine. Direct port of
lib/epub/opf.ts, using lxml's namespace-aware XML parsing instead of a literal
tag-name match — resolves dc:/opf: elements by namespace URI regardless of
which prefix the source EPUB happens to declare for them.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass

from lxml import etree

_OPF_NS = "http://www.idpf.org/2007/opf"
_DC_NS = "http://purl.org/dc/elements/1.1/"
_NSMAP = {"opf": _OPF_NS, "dc": _DC_NS}


@dataclass
class ManifestItem:
    id: str
    href: str
    media_type: str
    properties: str | None = None


@dataclass
class OpfData:
    opf_dir: str
    title: str
    authors: list[str]
    description: str
    language: str
    published_year: int | None
    page_count_estimate: int | None
    cover_href: str | None
    manifest: dict[str, ManifestItem]
    spine: list[str]  # manifest ids, in reading order
    guide: dict[str, str]  # href (fragment-stripped) -> EPUB2 <guide> reference type


def _text(el) -> str | None:
    return el.text.strip() if el is not None and el.text else None


def parse_opf(zip_file: zipfile.ZipFile, opf_path: str) -> OpfData:
    try:
        xml = zip_file.read(opf_path)
    except KeyError as err:
        raise ValueError(f"Not a valid EPUB: missing OPF package document at {opf_path}") from err

    root = etree.fromstring(xml)
    metadata_el = root.find("opf:metadata", _NSMAP)
    if metadata_el is None:
        raise ValueError(f"Not a valid EPUB: {opf_path} has no <metadata> element")

    opf_dir = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""

    title = _text(metadata_el.find("dc:title", _NSMAP)) or "Untitled"
    authors = [t for el in metadata_el.findall("dc:creator", _NSMAP) if (t := _text(el))]
    description = _text(metadata_el.find("dc:description", _NSMAP)) or ""
    language = _text(metadata_el.find("dc:language", _NSMAP)) or "en"

    date_str = _text(metadata_el.find("dc:date", _NSMAP))
    year_match = re.search(r"\d{4}", date_str) if date_str else None
    published_year = int(year_match.group()) if year_match else None

    format_str = _text(metadata_el.find("dc:format", _NSMAP))
    page_match = (
        re.search(r"(\d+)\s*p(ages)?\b", format_str, re.IGNORECASE) if format_str else None
    )
    page_count_estimate = int(page_match.group(1)) if page_match else None

    # Cover image: EPUB3 manifest item properties="cover-image", or EPUB2-style
    # <meta name="cover" content="manifest-id">.
    cover_id = None
    for meta in metadata_el.findall("opf:meta", _NSMAP):
        if meta.get("name") == "cover":
            cover_id = meta.get("content")
            break

    manifest: dict[str, ManifestItem] = {}
    manifest_el = root.find("opf:manifest", _NSMAP)
    for item in manifest_el.findall("opf:item", _NSMAP) if manifest_el is not None else []:
        item_id, href = item.get("id"), item.get("href")
        if not item_id or not href:
            continue
        manifest[item_id] = ManifestItem(
            id=item_id,
            href=href,
            media_type=item.get("media-type") or "",
            properties=item.get("properties"),
        )

    cover_href = None
    cover_by_property = next(
        (m for m in manifest.values() if m.properties and "cover-image" in m.properties), None
    )
    if cover_by_property:
        cover_href = cover_by_property.href
    elif cover_id and cover_id in manifest:
        cover_href = manifest[cover_id].href

    spine: list[str] = []
    spine_el = root.find("opf:spine", _NSMAP)
    for itemref in spine_el.findall("opf:itemref", _NSMAP) if spine_el is not None else []:
        idref = itemref.get("idref")
        if idref:
            spine.append(idref)

    # EPUB2 legacy front/back-matter classification (superseded by EPUB3
    # landmarks when both exist — see nav.py's classify_kind/merge). Kept
    # here rather than in nav.py since <guide> lives in the OPF, not the nav
    # document.
    guide: dict[str, str] = {}
    guide_el = root.find("opf:guide", _NSMAP)
    for reference in guide_el.findall("opf:reference", _NSMAP) if guide_el is not None else []:
        ref_type, href = reference.get("type"), reference.get("href")
        if ref_type and href:
            guide[href.split("#", 1)[0]] = ref_type

    return OpfData(
        opf_dir=opf_dir,
        title=title,
        authors=authors or ["Unknown"],
        description=description,
        language=language,
        published_year=published_year,
        page_count_estimate=page_count_estimate,
        cover_href=cover_href,
        manifest=manifest,
        spine=spine,
        guide=guide,
    )
