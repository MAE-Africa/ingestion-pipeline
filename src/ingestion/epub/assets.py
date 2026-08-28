"""Copies cover and in-body chapter images out of the EPUB zip and rewrites
each image passage's `src` to the public Supabase Storage URL published by
the output seam. Extends ingest.ts's cover-only copy to every image passage
(reader-issues #5).
"""

from __future__ import annotations

import posixpath
import re
import zipfile

from .. import output
from .passages import ExtractedPassage


def copy_cover(zip_file: zipfile.ZipFile, cover_zip_path: str, slug: str) -> str:
    data = zip_file.read(cover_zip_path)
    ext = posixpath.splitext(cover_zip_path)[1] or ".jpg"
    return output.write_cover(slug, data, ext)


def copy_chapter_images(
    zip_file: zipfile.ZipFile, passages: list[ExtractedPassage], slug: str
) -> None:
    """Mutates image passages' `src` in place: zip-internal path -> public path."""
    seen_by_zip_path: dict[str, str] = {}
    used_filenames: set[str] = set()

    for passage in passages:
        if passage.type != "image" or not passage.src:
            continue
        zip_path = passage.src
        # A passage may already point at the authoritative OPF cover, or at
        # an embedded data URI. Neither is a zip member to copy.
        if re.match(r"^(https?:|data:)", zip_path):
            continue
        if zip_path in seen_by_zip_path:
            passage.src = seen_by_zip_path[zip_path]
            continue
        try:
            data = zip_file.read(zip_path)
        except KeyError:
            passage.src = None  # referenced image wasn't actually in the archive
            continue

        filename = posixpath.basename(zip_path)
        if filename in used_filenames:
            # Different zip paths can share a basename (images/1/fig.jpg vs
            # images/2/fig.jpg) — disambiguate rather than silently overwrite.
            stem, ext = posixpath.splitext(filename)
            filename = f"{stem}-{len(used_filenames)}{ext}"
        used_filenames.add(filename)

        public_path = output.write_chapter_image(slug, filename, data)
        seen_by_zip_path[zip_path] = public_path
        passage.src = public_path
