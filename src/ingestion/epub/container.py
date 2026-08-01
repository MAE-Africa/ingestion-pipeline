"""Locates the OPF package document via META-INF/container.xml."""

from __future__ import annotations

import zipfile

from lxml import etree

_CONTAINER_NS = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}


def find_opf_path(zip_file: zipfile.ZipFile) -> str:
    try:
        container_xml = zip_file.read("META-INF/container.xml")
    except KeyError as err:
        raise ValueError("Not a valid EPUB: missing META-INF/container.xml") from err

    root = etree.fromstring(container_xml)
    rootfile = root.find(".//c:rootfiles/c:rootfile", _CONTAINER_NS)
    full_path = rootfile.get("full-path") if rootfile is not None else None
    if not full_path:
        raise ValueError("Not a valid EPUB: no rootfile full-path in container.xml")
    return full_path
