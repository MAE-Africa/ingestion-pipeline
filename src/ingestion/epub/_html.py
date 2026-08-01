"""Small shared helpers used by nav.py and passages.py."""

from __future__ import annotations

import re


def collapse_ws(text: str | None) -> str:
    return re.sub(r"[ \t\n\r\f]+", " ", text) if text else ""


def clean_text(el) -> str:
    return " ".join(el.text_content().split()) if el is not None else ""


def strip_fragment(href: str) -> str:
    return href.split("#", 1)[0]
