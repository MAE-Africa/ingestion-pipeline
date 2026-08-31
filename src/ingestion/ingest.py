"""Orchestration for the v2 pipeline: parse -> validate -> publish.

parse_epub is pure (zip in, validated BookDocument out); this module owns
side effects. `storage=None` selects Supabase; pass a LocalDirStorage (or
`dry_run_dir`) to publish the identical layout to a local directory.
"""

from __future__ import annotations

from .epubparser import ParsedBook, parse_epub
from .publish import LocalDirStorage, Storage, SupabaseStorage, publish_book


def ingest(
    epub_path: str,
    slug: str | None = None,
    storage: Storage | None = None,
    dry_run_dir: str | None = None,
) -> dict:
    parsed: ParsedBook = parse_epub(epub_path, slug)
    if storage is None:
        storage = LocalDirStorage(dry_run_dir) if dry_run_dir else SupabaseStorage()
    url = publish_book(epub_path, parsed, storage)
    book = parsed.book
    return {"slug": book["slug"], "title": book["metadata"]["title"], "url": url}


def run(epub_path: str, slug: str | None = None, dry_run_dir: str | None = None) -> None:
    result = ingest(epub_path, slug, dry_run_dir=dry_run_dir)
    print(f'Ingested "{result["title"]}" -> {result["url"]}')
