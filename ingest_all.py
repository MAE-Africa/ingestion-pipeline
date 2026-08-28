#!/usr/bin/env python
"""Batch-ingests every EPUB in documents/pending/ and moves successes to done/.

Usage (from ingestion/, with the venv active):
    python ingest_all.py
    python ingest_all.py path/to/other/dir

Every EPUB is attempted during each cycle. Successful files move to done/;
failed files remain in pending/ for a later retry cycle.
"""

from __future__ import annotations

import sys
import shutil
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from ingestion import pipeline

_DEFAULT_SOURCE_DIR = _REPO_ROOT / "documents" / "pending"
_DEFAULT_DONE_DIR = _REPO_ROOT / "documents" / "done"


def main(source_dir: Path) -> int:
    if not source_dir.is_dir():
        print(f"Not a directory: {source_dir}", file=sys.stderr)
        return 1

    epub_paths = sorted(p for p in source_dir.iterdir() if p.suffix.lower() == ".epub")
    if not epub_paths:
        print(f"No .epub files found in {source_dir}", file=sys.stderr)
        return 0

    _DEFAULT_DONE_DIR.mkdir(parents=True, exist_ok=True)
    processed = 0
    failed: list[tuple[Path, Exception]] = []
    for epub_path in epub_paths:
        print(f"--- {epub_path.name} ---", flush=True)
        try:
            pipeline.run(str(epub_path))
            done_path = _DEFAULT_DONE_DIR / epub_path.name
            if done_path.exists():
                done_path.unlink()
            shutil.move(str(epub_path), str(done_path))
            # print(f"  moved to {done_path}", flush=True)
            processed += 1
        except Exception as err:
            print(f"  FAILED: {err}", file=sys.stderr, flush=True)
            failed.append((epub_path, err))

    print(
        f"\n{processed}/{len(epub_paths)} ingested successfully; "
        f"{len(failed)} failed and remain in pending/.",
        flush=True,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    source = Path(sys.argv[1]) if len(sys.argv) > 1 else _DEFAULT_SOURCE_DIR
    raise SystemExit(main(source))
