"""Supabase publishing seam for canonical BookDocument JSON and assets.

This module owns the only write path for EPUB publishing:
- upload cover/image assets into the `library` bucket,
- upload the final JSON to `books/<slug>.json`,
- upsert the matching row in `public.materials`.

The EPUB parser/build pipeline stays local and pure; once a BookDocument is
assembled and validated, this seam turns it into published storage objects.
"""

from __future__ import annotations

import json
import mimetypes
from io import BytesIO
from functools import lru_cache
from pathlib import Path
from typing import Any

from decouple import AutoConfig, UndefinedValueError
from PIL import Image
from supabase import Client, create_client

_REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG = AutoConfig(search_path=str(_REPO_ROOT))
_BUCKET = "library"
_JSON_PREFIX = "books"
_COVER_PREFIX = "covers"
_THUMBNAIL_SUFFIX = "-thumbnail.webp"
_IMAGE_PREFIX = "images"
_AUDIO_PREFIX = "audiobooks"


def _config(*names: str) -> str:
    for name in names:
        try:
            return CONFIG(name)
        except UndefinedValueError:
            continue
    joined = ", ".join(names)
    raise RuntimeError(f"Missing required Supabase environment variable; expected one of: {joined}")


@lru_cache(maxsize=1)
def get_supabase_client() -> Client:
    url = _config("SUPABASE_URL")
    key = _config(
        "SUPABASE_SECRET_KEY",
        "SUPABASE_PUBLISHABLE_KEY",
    )
    return create_client(url, key)


def _public_url(path: str) -> str:
    base = _config("SUPABASE_URL").rstrip("/")
    clean_path = path.lstrip("/")
    return f"{base}/storage/v1/object/public/{_BUCKET}/{clean_path}"


def _storage_upload(path: str, data: bytes, content_type: str) -> str:
    client = get_supabase_client()
    storage = client.storage.from_(_BUCKET)
    storage.upload(
        path,
        data,
        file_options={
            "content-type": content_type,
            "upsert": "true",
        },
    )
    return _public_url(path)


def _guess_content_type(path: str, default: str = "application/octet-stream") -> str:
    guessed, _ = mimetypes.guess_type(path)
    return guessed or default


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
        "children": [_manifest_section(child) for child in (section.get("children") or [])],
        # Tracks are alternate narrators, not consecutive audio segments.
        "audioDurationMs": max((track.get("durationMs", 0) for track in tracks), default=0),
        "narratorIds": narrator_ids,
    }


def _build_manifest(book: dict[str, Any]) -> dict[str, Any]:
    """Build navigation-only metadata; never copy content-bearing fields."""
    return {
        "schemaVersion": 1,
        "slug": book["slug"],
        "toc": [_manifest_section(section) for section in book.get("sections", [])],
        "spine": list(book.get("spine", [])),
    }


def _build_material_payload(
    book: dict[str, Any], json_storage_path: str, thumbnail_url: str
) -> dict[str, Any]:
    metadata = book["metadata"]
    slug = book["slug"]
    return {
        "slug": slug,
        "material_type": "book",
        "title": metadata["title"],
        "author": metadata["author"],
        "description": metadata["description"],
        "cover_url": metadata["cover"],
        "thumbnail_url": thumbnail_url,
        "language": metadata["language"],
        "published_year": metadata.get("publishedYear"),
        "page_count_estimate": metadata["pageCountEstimate"],
        "categories": [],
        "narrator_count": len(book.get("narrators", [])),
        "json_storage_path": json_storage_path,
        "status": "published",
    }


def fetch_material_by_slug(slug: str) -> dict[str, Any] | None:
    response = (
        get_supabase_client()
        .table("materials")
        .select("*")
        .eq("slug", slug)
        .limit(1)
        .execute()
    )
    data = response.data or []
    return data[0] if data else None


def write_cover(slug: str, image_bytes: bytes, ext: str) -> str:
    """Upload the original cover and a compact WebP thumbnail."""
    content_type = _guess_content_type(f"cover{ext}", "application/octet-stream")
    cover_path = f"{_COVER_PREFIX}/{slug}{ext}"
    cover_url = _storage_upload(cover_path, image_bytes, content_type)

    with Image.open(BytesIO(image_bytes)) as image:
        image = image.convert("RGB")
        image.thumbnail((640, 640), Image.Resampling.LANCZOS)
        thumbnail_buffer = BytesIO()
        image.save(thumbnail_buffer, format="WEBP", quality=85, method=6)
    _storage_upload(
        f"{_COVER_PREFIX}/{slug}{_THUMBNAIL_SUFFIX}",
        thumbnail_buffer.getvalue(),
        "image/webp",
    )
    return cover_url


def write_chapter_image(slug: str, filename: str, image_bytes: bytes) -> str:
    """Upload an extracted in-body image and return the public URL."""
    storage_path = f"{_IMAGE_PREFIX}/{slug}/{filename}"
    return _storage_upload(storage_path, image_bytes, _guess_content_type(filename))


def write_narration_asset(slug: str, filename: str, audio_bytes: bytes) -> str:
    """Upload a narration asset and return the public URL."""
    storage_path = f"{_AUDIO_PREFIX}/{slug}/{filename}"
    return _storage_upload(storage_path, audio_bytes, _guess_content_type(filename, "audio/mpeg"))


def write_book_document(book: dict[str, Any]) -> str:
    """Publish the document, navigation manifest, and materials row."""
    json_storage_path = f"{_JSON_PREFIX}/{book['slug']}.json"
    json_bytes = (json.dumps(book, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _storage_upload(json_storage_path, json_bytes, "application/json")

    manifest_path = f"{_JSON_PREFIX}/{book['slug']}-manifest.json"
    manifest_bytes = (
        json.dumps(_build_manifest(book), indent=2, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    _storage_upload(manifest_path, manifest_bytes, "application/json")

    thumbnail_url = (
        _public_url(f"{_COVER_PREFIX}/{book['slug']}{_THUMBNAIL_SUFFIX}")
        if book.get("metadata", {}).get("cover")
        else ""
    )
    payload = _build_material_payload(book, json_storage_path, thumbnail_url)
    get_supabase_client().table("materials").upsert(payload, on_conflict="slug").execute()
    return _public_url(json_storage_path)
