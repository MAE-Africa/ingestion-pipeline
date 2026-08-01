#!/usr/bin/env python
"""Batch-ingests every EPUB in books/ (or a given directory).

Usage (from ingestion/, with the venv active):
    python ingest_all.py
    python ingest_all.py path/to/other/dir

One bad EPUB doesn't stop the rest of the batch — failures are collected and
reported at the end, with a nonzero exit code iff any book failed.
"""

from __future__ import annotations

import sys
from pathlib import Path

from ingestion import pipeline

_REPO_ROOT = Path(__file__).resolve().parent
_DEFAULT_SOURCE_DIR = _REPO_ROOT / "books"


def main(source_dir: Path) -> int:
    if not source_dir.is_dir():
        print(f"Not a directory: {source_dir}", file=sys.stderr)
        return 1

    epub_paths = sorted(p for p in source_dir.iterdir() if p.suffix.lower() == ".epub")
    if not epub_paths:
        print(f"No .epub files found in {source_dir}", file=sys.stderr)
        return 1

    failures: list[tuple[Path, Exception]] = []
    for epub_path in epub_paths:
        print(f"--- {epub_path.name} ---")
        try:
            pipeline.run(str(epub_path))
        except Exception as err:  # one bad book shouldn't abort the batch
            failures.append((epub_path, err))
            print(f"  FAILED: {err}", file=sys.stderr)

    print(f"\n{len(epub_paths) - len(failures)}/{len(epub_paths)} ingested successfully.")
    if failures:
        print("Failed:", file=sys.stderr)
        for epub_path, err in failures:
            print(f"  {epub_path.name}: {err}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    source = Path(sys.argv[1]) if len(sys.argv) > 1 else _DEFAULT_SOURCE_DIR
    raise SystemExit(main(source))
