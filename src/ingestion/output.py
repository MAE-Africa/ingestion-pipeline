"""The one seam that knows where a BookDocument and its assets get written.

Today: local books/ at this repo's own root. Later: swap these bodies for Supabase
Storage/DB writes; pipeline.py and everything upstream of it stays unchanged.
"""

import json
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
BOOKS_DIR = _REPO_ROOT / "books"
COVERS_DIR = _REPO_ROOT / "books" / "covers"
IMAGES_DIR = _REPO_ROOT / "books" / "images"


def write_book_document(book: dict[str, Any]) -> Path:
    BOOKS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = BOOKS_DIR / f"{book['slug']}.json"
    out_path.write_text(json.dumps(book, indent=2) + "\n")
    return out_path


def write_cover(slug: str, image_bytes: bytes, ext: str) -> str:
    """Writes the cover image and returns the public path stored in metadata.cover."""
    COVERS_DIR.mkdir(parents=True, exist_ok=True)
    dest = COVERS_DIR / f"{slug}{ext}"
    dest.write_bytes(image_bytes)
    return f"/covers/{slug}{ext}"


def write_chapter_image(slug: str, filename: str, image_bytes: bytes) -> str:
    """Writes an in-body chapter image and returns the public path for Passage.src."""
    dest_dir = IMAGES_DIR / slug
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / filename
    dest.write_bytes(image_bytes)
    return f"/images/{slug}/{filename}"
