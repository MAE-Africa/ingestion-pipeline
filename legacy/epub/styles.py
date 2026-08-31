"""Learns which CSS classes mean italic/bold from the EPUB's own stylesheets.

Calibre-converted EPUBs rarely use semantic `<i>`/`<b>`/`<em>`/`<strong>`
tags — emphasis lives in class-styled spans (`<span class="italic">`, or
generated names like `.calibre2 { font-style: italic }` where the class name
carries no hint at all). Pandoc maps such spans to plain transparent Span
nodes, so every italic and bold in the book silently vanishes — from prose
marks and from the all-bold-first-row table header heuristic alike. The only
reliable signal is the book's own CSS, so this module extracts it: the sets
of class names whose rules declare `font-style: italic|oblique` or
`font-weight: bold|bolder|600+`.

Deliberately simple selector handling: only bare class selectors (`.foo`,
`span.foo`, comma lists thereof) are honored. Descendant/complex selectors
are skipped — attributing their styles to a class regardless of context
would over-apply them, and simple selectors are what conversion tools
actually emit for character styling.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field

from .opf import ManifestItem

_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_CLASS_SELECTOR = re.compile(r"^[A-Za-z0-9]*\.([A-Za-z0-9_-]+)$")
_ITALIC = re.compile(r"font-style\s*:\s*(italic|oblique)", re.I)
_BOLD = re.compile(r"font-weight\s*:\s*(bold\b|bolder\b|[6-9]00)", re.I)


@dataclass
class StyleClasses:
    italic: set[str] = field(default_factory=set)
    bold: set[str] = field(default_factory=set)

    def update_from_css(self, css: str) -> None:
        css = _COMMENT.sub(" ", css)
        for selectors, body in _RULE.findall(css):
            italic = _ITALIC.search(body) is not None
            bold = _BOLD.search(body) is not None
            if not italic and not bold:
                continue
            for selector in selectors.split(","):
                m = _CLASS_SELECTOR.match(selector.strip())
                if not m:
                    continue
                if italic:
                    self.italic.add(m.group(1))
                if bold:
                    self.bold.add(m.group(1))

    def merged_with_inline(self, css_texts: list[str]) -> "StyleClasses":
        """A copy extended with a chapter's own `<style>` blocks — chapter-
        local so one chapter's rules never leak into another's extraction."""
        merged = StyleClasses(set(self.italic), set(self.bold))
        for css in css_texts:
            merged.update_from_css(css)
        return merged


def parse_style_classes(
    zip_file: zipfile.ZipFile, manifest: dict[str, ManifestItem], opf_dir: str
) -> StyleClasses:
    styles = StyleClasses()
    for item in manifest.values():
        if item.media_type != "text/css":
            continue
        try:
            css = zip_file.read(opf_dir + item.href).decode("utf-8", "replace")
        except KeyError:
            continue
        styles.update_from_css(css)
    return styles
