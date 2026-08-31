"""Href normalization — the one rule that kills a whole class of silent
failures (nav docs in subdirectories, percent-encoded filenames): every href
found anywhere in the book is resolved against its *own document's*
directory, URL-decoded, and normalized before it is ever compared to a
manifest path. All indexes key on the normalized zip-internal path."""

from __future__ import annotations

import posixpath
import re
from urllib.parse import unquote

_EXTERNAL = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*:|//)")


def is_external(href: str) -> bool:
    return bool(_EXTERNAL.match(href))


def normalize(path: str) -> str:
    return posixpath.normpath(unquote(path)).lstrip("/") if path else ""


def resolve(base_dir: str, href: str) -> tuple[str | None, str | None]:
    """(zip path, fragment) for an internal href relative to `base_dir`,
    or (None, None) for external URLs. A fragment-only href ("#x") returns
    ("", fragment) — the caller knows its own document path."""
    if is_external(href):
        return None, None
    raw_path, _, fragment = href.partition("#")
    fragment = unquote(fragment) or None
    if not raw_path:
        return "", fragment
    joined = posixpath.join(base_dir, unquote(raw_path)) if base_dir else unquote(raw_path)
    return posixpath.normpath(joined).lstrip("/"), fragment


def dir_of(zip_path: str) -> str:
    return posixpath.dirname(zip_path)
