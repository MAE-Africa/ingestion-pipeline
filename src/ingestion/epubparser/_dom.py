"""HTML5 parsing front door for content and nav documents.

html5lib runs the exact WHATWG algorithm, which buys browser-identical
recovery for the real-world corruption EPUBs contain: stray anchors between
table rows get foster-parented out (instead of destroying the table),
`<?pagebreak?>` processing instructions become comment nodes (instead of
leaking literal text), and misnesting is repaired deterministically.

Two deliberate choices verified against html5lib 1.1:
- `treebuilder="etree"` with `namespaceHTMLElements=False` — plain tag names
  and literal `epub:type` attributes. (The lxml treebuilder coerces
  `epub:type` into `epubU0003Atype`, destroying it.)
- Bytes are decoded *here*, per the OCF spec (UTF-8 unless self-declared),
  because html5lib's own fallback is windows-1252 per the HTML5 spec — wrong
  for EPUB, and the source of curly-quote mojibake in books that omit any
  declaration (common after DRM-stripping).

Comment/PI nodes have a non-str `.tag` in ElementTree; every walker must
skip them (`isinstance(el.tag, str)`) or their payload leaks into text.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET

import html5lib

_XML_DECL_ENCODING = re.compile(rb'<\?xml[^>]*encoding=["\']([A-Za-z0-9_.\-]+)')
_META_CHARSET = re.compile(rb'<meta[^>]+charset=["\']?\s*([A-Za-z0-9_.\-]+)', re.I)


def decode_html(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    head = data[:1024]
    m = _XML_DECL_ENCODING.search(head) or _META_CHARSET.search(head)
    codec = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    try:
        return data.decode(codec, "replace")
    except LookupError:
        return data.decode("utf-8", "replace")


def parse_document(data: bytes | str) -> ET.Element:
    text = decode_html(data) if isinstance(data, bytes) else data
    return html5lib.parse(text, treebuilder="etree", namespaceHTMLElements=False)


def body_of(root: ET.Element) -> ET.Element:
    return root.find("body") if root.find("body") is not None else root


def is_element(node) -> bool:
    return isinstance(getattr(node, "tag", None), str)


def clean_text(el) -> str:
    """Whitespace-collapsed text content, skipping comment/PI payloads."""
    parts: list[str] = []

    def visit(node) -> None:
        if is_element(node):
            if node.text:
                parts.append(node.text)
            for child in node:
                visit(child)
                if child.tail:
                    parts.append(child.tail)

    visit(el)
    return " ".join("".join(parts).split())
