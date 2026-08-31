"""Publishing seam for the v2 pipeline: validated BookDocument -> storage.

Fixes over the legacy output.py seam, per the redesign decisions:

- **Validate-first ordering.** parse_epub validates before this module runs;
  assets upload only for an already-valid document, URLs are rewritten in,
  and the result re-validates before the JSON itself uploads — a book that
  fails validation never leaves orphaned objects in the bucket.
- **A Storage protocol instead of module globals.** SupabaseStorage is the
  production path; LocalDirStorage writes the same layout to a local
  directory for --dry-run and tests (no monkeypatching by name).
- **The materials row preserves curated fields.** categories and status are
  read from the existing row and kept; only new rows get categories=[] and
  status="published".
- **The thumbnail URL is what was actually uploaded**, not a synthesized
  guess.
- Public URLs are percent-encoded per path segment.
"""

from __future__ import annotations

import json
import mimetypes
import posixpath
import zipfile
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from . import validate
from .epubparser import ParsedBook

_BUCKET = "library"
_JSON_PREFIX = "books"
_COVER_PREFIX = "covers"
_THUMBNAIL_SUFFIX = "-thumbnail.webp"
_IMAGE_PREFIX = "images"


class Storage(Protocol):
    def upload(self, path: str, data: bytes, content_type: str) -> str:
        """Store bytes at `path` inside the library bucket; return the
        public URL."""
        ...

    def fetch_material(self, slug: str) -> dict[str, Any] | None: ...

    def upsert_material(self, payload: dict[str, Any]) -> None: ...


class SupabaseStorage:
    def __init__(self) -> None:
        from decouple import AutoConfig, UndefinedValueError

        repo_root = Path(__file__).resolve().parents[2]
        config = AutoConfig(search_path=str(repo_root))

        def read(*names: str) -> str:
            for name in names:
                try:
                    return config(name)
                except UndefinedValueError:
                    continue
            raise RuntimeError(f"Missing Supabase configuration; expected one of: {', '.join(names)}")

        self._url = read("SUPABASE_URL").rstrip("/")
        self._key = read("SUPABASE_SECRET_KEY", "SUPABASE_PUBLISHABLE_KEY")

    @lru_cache(maxsize=1)
    def _client(self):
        from supabase import create_client

        return create_client(self._url, self._key)

    def _public_url(self, path: str) -> str:
        encoded = "/".join(quote(part) for part in path.strip("/").split("/"))
        return f"{self._url}/storage/v1/object/public/{_BUCKET}/{encoded}"

    def upload(self, path: str, data: bytes, content_type: str) -> str:
        storage = self._client().storage.from_(_BUCKET)
        storage.upload(path, data, file_options={"content-type": content_type, "upsert": "true"})
        return self._public_url(path)

    def fetch_material(self, slug: str) -> dict[str, Any] | None:
        response = (
            self._client().table("materials").select("*").eq("slug", slug).limit(1).execute()
        )
        data = response.data or []
        return data[0] if data else None

    def upsert_material(self, payload: dict[str, Any]) -> None:
        self._client().table("materials").upsert(payload, on_conflict="slug").execute()


class LocalDirStorage:
    """Same layout, written under a local directory — the --dry-run and test
    backend. The materials table becomes materials.json in the root."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def upload(self, path: str, data: bytes, content_type: str) -> str:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return f"local://{_BUCKET}/{path}"

    def _materials_file(self) -> Path:
        return self.root / "materials.json"

    def _read_materials(self) -> dict[str, dict]:
        f = self._materials_file()
        return json.loads(f.read_text()) if f.exists() else {}

    def fetch_material(self, slug: str) -> dict[str, Any] | None:
        return self._read_materials().get(slug)

    def upsert_material(self, payload: dict[str, Any]) -> None:
        materials = self._read_materials()
        materials[payload["slug"]] = payload
        self._materials_file().write_text(json.dumps(materials, indent=2, ensure_ascii=False))


def _content_type(path: str, default: str = "application/octet-stream") -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or default


def _unique_filename(zip_path: str, used: set[str]) -> str:
    base = posixpath.basename(zip_path) or "asset"
    if base not in used:
        used.add(base)
        return base
    stem, dot, ext = base.rpartition(".")
    if not dot:
        stem, ext = base, ""
    n = 2
    while f"{stem}-{n}{'.' + ext if ext else ''}" in used:
        n += 1
    name = f"{stem}-{n}{'.' + ext if ext else ''}"
    used.add(name)
    return name


def _upload_cover(
    zip_file: zipfile.ZipFile, cover_path: str, slug: str, storage: Storage
) -> tuple[str, str]:
    """(cover_url, thumbnail_url); thumbnail_url is empty if thumbnailing
    fails (e.g. an SVG cover Pillow can't read) — a bad cover must not fail
    the whole ingest."""
    from PIL import Image

    data = zip_file.read(cover_path)
    ext = posixpath.splitext(cover_path)[1] or ".jpg"
    cover_url = storage.upload(
        f"{_COVER_PREFIX}/{slug}{ext}", data, _content_type(cover_path)
    )
    thumbnail_url = ""
    try:
        with Image.open(BytesIO(data)) as image:
            image = image.convert("RGB")
            image.thumbnail((640, 640), Image.Resampling.LANCZOS)
            buffer = BytesIO()
            image.save(buffer, format="WEBP", quality=85, method=6)
        thumbnail_url = storage.upload(
            f"{_COVER_PREFIX}/{slug}{_THUMBNAIL_SUFFIX}", buffer.getvalue(), "image/webp"
        )
    except Exception:
        pass
    return cover_url, thumbnail_url


def _rewrite_images(sections: list[dict], url_by_path: dict[str, str]) -> None:
    for section in sections:
        for passage in section["passages"]:
            src = passage.get("src")
            if src and src in url_by_path:
                passage["src"] = url_by_path[src]
            elif src and not src.startswith(("http:", "https:", "data:", "local:")):
                passage.pop("src", None)  # asset missing from the zip
        _rewrite_images(section["children"], url_by_path)


def _manifest_section(section: dict[str, Any]) -> dict[str, Any]:
    tracks = (section.get("audio") or {}).get("narratorTracks") or []
    narrator_ids: list[str] = []
    for track in tracks:
        narrator_id = track.get("narratorId")
        if narrator_id and narrator_id not in narrator_ids:
            narrator_ids.append(narrator_id)
    return {
        "id": section["id"],
        "label": section.get("title") or "",
        "kind": section["kind"],
        "passageCount": len(section.get("passages") or []),
        "children": [_manifest_section(c) for c in (section.get("children") or [])],
        # Tracks are alternate narrators, not consecutive audio segments.
        "audioDurationMs": max((t.get("durationMs", 0) for t in tracks), default=0),
        "narratorIds": narrator_ids,
    }


def build_manifest(book: dict[str, Any]) -> dict[str, Any]:
    """Navigation-only projection. Sections with no passages are genuine nav
    labels (duplicate TOC targets, grouping parts): passageCount 0 tells the
    reader to route them to the next spine section."""
    return {
        "schemaVersion": 1,
        "slug": book["slug"],
        "toc": [_manifest_section(s) for s in book.get("sections", [])],
        "spine": list(book.get("spine", [])),
    }


def publish_book(epub_path: str, parsed: ParsedBook, storage: Storage) -> str:
    """Uploads assets, rewrites URLs, re-validates, publishes JSON +
    manifest, upserts the materials row. Returns the book JSON's URL."""
    book = parsed.book
    slug = book["slug"]

    url_by_path: dict[str, str] = {}
    cover_url = thumbnail_url = ""
    with zipfile.ZipFile(epub_path) as zip_file:
        if parsed.cover_path:
            try:
                cover_url, thumbnail_url = _upload_cover(zip_file, parsed.cover_path, slug, storage)
                url_by_path[parsed.cover_path] = cover_url
            except KeyError:
                pass
        used: set[str] = set()
        for zip_path in parsed.image_paths:
            if zip_path in url_by_path:
                continue
            try:
                data = zip_file.read(zip_path)
            except KeyError:
                continue
            filename = _unique_filename(zip_path, used)
            url_by_path[zip_path] = storage.upload(
                f"{_IMAGE_PREFIX}/{slug}/{filename}", data, _content_type(filename)
            )

    book["metadata"]["cover"] = cover_url
    _rewrite_images(book["sections"], url_by_path)
    validate.validate_book_document(book)

    json_storage_path = f"{_JSON_PREFIX}/{slug}.json"
    json_bytes = (json.dumps(book, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    book_url = storage.upload(json_storage_path, json_bytes, "application/json")

    manifest_bytes = (
        json.dumps(build_manifest(book), indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    storage.upload(f"{_JSON_PREFIX}/{slug}-manifest.json", manifest_bytes, "application/json")

    existing = storage.fetch_material(slug)
    metadata = book["metadata"]
    payload = {
        "slug": slug,
        "material_type": "book",
        "title": metadata["title"],
        "author": metadata["author"],
        "description": metadata["description"],
        "cover_url": cover_url,
        "thumbnail_url": thumbnail_url,
        "language": metadata["language"],
        "published_year": metadata.get("publishedYear"),
        "page_count_estimate": metadata["pageCountEstimate"],
        "categories": (existing or {}).get("categories") or [],
        "narrator_count": len(book.get("narrators", [])),
        "json_storage_path": json_storage_path,
        "status": (existing or {}).get("status") or "published",
    }
    storage.upsert_material(payload)
    return book_url
