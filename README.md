# Ingestion Service

This repository ingests editorial EPUBs and publishes books into Supabase. The target state is:

1. Parse a source EPUB into the canonical `BookDocument` JSON.
2. Upload extracted assets and the JSON into the Supabase `library` bucket.
3. Upsert the matching row in `public.materials`.
4. Treat TTS and embeddings as separate phases that operate on already-published books.

The immediate focus is EPUB ingestion and publishing. TTS and embeddings are interfaces to wire in later.

## Operating Model

The ingestion pipeline is phase-based, not “do everything at once.”

- `epub` phase: starts from a local EPUB file, extracts content, and publishes the book to Supabase.
- `tts` phase: starts from an existing book identity `material_id`, fetches the published JSON, generates narration, and republishes the updated JSON plus audio.
- `embeddings` phase: starts from an existing book identity, fetches the published JSON, generates embeddings, and persists them in the chosen downstream store.

Only the EPUB phase is expected to read from local files. TTS and embeddings should read from Supabase once they exist.

## Identity And Upserts

`slug` is the unique published identity for a book.

- If a `materials` row already exists for that slug, republish/update it.
- If no row exists, create it.
- Apply the same rule to EPUB, TTS, and embeddings so reruns are idempotent.

This prevents duplicate rows and keeps later phases aligned with the same published book record.

## Local Intake Folders

Use a simple filesystem queue for EPUB intake:

- `documents/pending/` contains EPUBs waiting to be processed.
- `documents/done/` contains EPUBs that were successfully ingested and published.

Batch ingest should read `documents/pending/*.epub` and attempt every file in each cycle. A file moves to `documents/done/` only after all Supabase writes for that book succeed; failed files remain in `pending/` for the next retry cycle.

This makes retries simple:

- Fix the failing issue.
- Re-run the batch.
- Continue with the failed EPUBs still in `pending`.

## Batch Command

The intended operator entrypoint is a Makefile target:

- `make ingest`

That target should run the Python ingestion command against every EPUB in `documents/pending/`. A failed book must not prevent later books from being attempted; the command reports failure after the cycle so the remaining files can be retried.

Future Make targets can follow the same pattern:

- `make narrate MATERIAL_ID=<id>`
- `make embeddings MATERIAL_ID=<id>`

## Canonical Artifacts

Each published book has three required persisted artifacts:

1. A canonical `BookDocument` JSON stored in the Supabase `library` bucket at `books/<slug>.json`.
2. A navigation-only manifest at `books/<slug>-manifest.json`.
3. A compact cover thumbnail at `covers/<slug>-thumbnail.webp` when a cover exists.

The published row in `public.materials` points to the full JSON and stores searchable book metadata.

Do not mark a book published unless both writes succeed.
The `slug` column should be treated as unique for the published material.

## Supabase Contract

The publishing layer must use one Supabase bucket named `library`.

Required storage prefixes:

- `books/<slug>.json` for the canonical book JSON.
- `books/<slug>-manifest.json` for navigation metadata only.
- `audiobooks/<slug>/...` for narration MP3 files.
- `covers/<slug>.<ext>` for cover images, preserving the source EPUB format.
- `covers/<slug>-thumbnail.webp` for approximately 320px-wide thumbnails.
- `images/<slug>/...` for extracted body images.

Published JSON and database rows must contain public, directly fetchable URLs, not private object paths.

The `materials` row must be upserted with the published metadata and storage reference fields described in the backend contract. It must not include the removed `toc`, `toc_titles`, `spine`, or `search_vector` columns.

## Current Code Shape

EPUB parsing lives in `src/ingestion/epubparser/` (html5lib-based, no pandoc):

- `package.py` — container.xml + OPF: metadata, manifest, spine, guide, cover.
- `toc.py` — EPUB3 nav / NCX fallback into a fragment-aware TOC tree; landmarks/guide kinds.
- `css.py` — stylesheet class semantics (italic/bold) for Calibre-style markup.
- `content.py` — one HTML5 parse per spine file, walked directly into structured passages plus an anchor map.
- `notes.py` / `document.py` — file-scoped note resolution and TOC-driven section assembly (fragment splitting, invariant checks, schema validation).

`publish.py` owns the Supabase seam (validate-first ordering, `Storage`
protocol with a local-directory backend for `--dry-run`), and `ingest.py`
orchestrates parse -> publish. The retired pandoc pipeline is archived under
`legacy/` for reference.

## Development Notes

- No external binaries are required; parsing is pure Python (`html5lib`, `lxml`).
- `ingestion ingest <book.epub> --dry-run <dir>` publishes the full layout to a local directory instead of Supabase.
