"""Greenfield EPUB parser: zip -> BookDocument, no Pandoc.

Every content document is parsed exactly once with html5lib (the WHATWG
HTML5 algorithm — browser-identical recovery for malformed markup), walked
directly into structured passages, and assembled into sections by the TOC
tree with fragment-aware splitting. See document.parse_epub for the API.
"""

__all__ = ["ParsedBook", "parse_epub"]


def __getattr__(name):
    if name in __all__:
        from . import document

        return getattr(document, name)
    raise AttributeError(name)
