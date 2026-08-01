# Ingestion Service — Handoff Spec

Turns editorial-provided EPUBs into the `BookDocument` JSON the MAE platform reads, and will
grow into two more jobs that belong in the same pipeline: generating audiobooks (Kokoro TTS)
and ingesting Substack posts as the same kind of readable/listenable content. All three should
end up in the same Supabase Storage bucket the platform reads as its CDN.

This doc is the spec for turning this folder (currently a subdirectory of the `platform`
monorepo, ignored by its root `.gitignore`) into its own repo and monoservice. It assumes no
prior context beyond "we ingest books."

## Architecture: EPUB → BookDocument

`src/ingestion/pipeline.py` orchestrates a straight pipeline, one stage per file:

| Stage | File | Job |
|---|---|---|
| Locate | `epub/container.py` | Find the OPF package doc via `META-INF/container.xml` |
| Metadata | `epub/opf.py` | Parse title/author/manifest/spine/cover from the OPF |
| Structure | `epub/nav.py` | Parse the EPUB's own nav (`<nav epub:type="toc">` or NCX) into a tree, and landmarks/guide into a front/body/back classification |
| Content | `epub/passages.py` | For each spine item's HTML, extract paragraphs/headings/blockquotes/images into `Passage[]`, via Pandoc's HTML→AST (`pypandoc`), not a hand-rolled HTML parser |
| Footnotes | `epub/notes.py` | Resolve inline footnote markers to `Mark(kind="note")` + collect note bodies into `Note[]` |
| Assets | `epub/assets.py` | Copy the cover and any in-body images out of the zip |
| Validate | `validate.py` | Check the assembled dict against `schema/book-document.schema.json` before anything is written |
| Write | `output.py` | The one place that knows the output destination |

`output.py` and `validate.py` resolve the output destination and the schema file relative to
this repo's own root (`books/` and `schema/`, both siblings of `src/`) — not the `platform`
monorepo. `schema/book-document.schema.json` is a vendored copy of the app repo's own copy;
keeping the two in sync by hand when the shape changes is on whoever makes that change.

The output is **content-first, not chapter-first**: a book is a recursive `Section` tree
mirroring the EPUB's own nav depth, not a flattened `chapters[]`/`parts[]` pair. A chapter is
just a `Section` with passages and no children; a part is a `Section` with children and usually
no passages of its own. No title or chapter number is ever synthesized — `Section.title` is the
nav's own text verbatim, or absent if the EPUB's own TOC didn't list that page. This replaced an
earlier flat design that produced real bugs (a TOC page's own listing text like "Chapter 9"
getting mistaken for its own title).

Entry point: `ingestion ingest <epub_path> [--slug SLUG]` → `<slug>.json` + copied assets.
`ingest_all.py` batches every `.epub` in a directory (was `content/epub-source/`, now `books/`
— see Setup).

## The data contract

This is what the frontend (Next.js app, separate repo) actually consumes — the only thing that
matters is that this JSON shape never breaks silently.

```
BookDocument
├── schemaVersion: 3
├── id, slug: string
├── metadata: { title, author, description, cover, language, pageCountEstimate, publishedYear? }
├── narrators: Narrator[]                    # { id, name, avatar? } — empty until TTS runs
├── sections: Section[]                      # top-level tree, spine order
├── spine: string[]                          # flat, ordered ids of every section with real
│                                             # content — what next/prev and audio are keyed to
└── notes: Note[]                             # { id, sectionId, marker, text }

Section
├── id: string
├── title?: string                           # nav's own text, or absent — never guessed
├── kind: "front" | "body" | "back" | "unknown"
├── passages: Passage[]
├── children: Section[]                      # arbitrary depth
└── audio?: SectionAudio                     # narratorTracks[], words[] — see Audiobooks below

Passage
├── id, index
├── type: "paragraph" | "heading" | "blockquote" | "image"
├── text: string                             # or alt text, for images
├── level?: 1-6                              # headings only
├── marks?: Mark[]                           # { start, end, kind: "em"|"strong"|"note", noteId? }
└── src?, caption?                           # images only
```

The full, authoritative shape is `schema/book-document.schema.json` — read that file, not this
summary, before changing anything. It's hand-written and enforced at runtime on the Python side
via the `jsonschema` package (`validate.py`); the frontend's TypeScript/Zod schema is
code-generated from this same file (`json-schema-to-zod`), so there's exactly one place to edit
when the shape changes.

## Directory layout (target)

```
ingestion/
  README.md                 # this file
  .gitignore
  pyproject.toml
  schema/
    book-document.schema.json
  books/
    <slug>.epub              # editorial-provided source
    <slug>.json               # ingested output — what output.write_book_document() writes
    covers/<slug>.<ext>
    images/<slug>/<file>
  src/ingestion/
    cli.py                  # `ingest`, `narrate`
    pipeline.py
    validate.py
    output.py                # the seam: BookDocument -> disk today, Supabase later
    epub/                     # container, opf, nav, passages, notes, assets
    tts/                       # base.py (Protocol, unimplemented), types.py
  tests/
```

## Setup

**Prerequisite: Pandoc itself, installed separately.** `pypandoc` in `pyproject.toml` is only a
thin Python wrapper — it does not ship the `pandoc` binary, and `pip`/`uv` will not install it.
Install it however fits your OS:

- **macOS**: `brew install pandoc`. If Homebrew wants to build from source instead of pulling a
  bottle (can happen on older macOS versions — it means compiling Pandoc's entire Haskell
  toolchain), skip it and grab the `.pkg` installer from
  https://github.com/jgm/pandoc/releases instead.
- **Linux**: your package manager's `pandoc` (`apt install pandoc`, `dnf install pandoc`, etc.)
  is usually old — prefer the `.deb`/`.rpm`/tarball from
  https://github.com/jgm/pandoc/releases for a current version.
- **Windows**: the `.msi` installer from https://github.com/jgm/pandoc/releases, or
  `winget install pandoc` / `choco install pandoc`.

Either let the installer put `pandoc` on `PATH`, or extract just the binary to
`ingestion/.bin/pandoc` (gitignored — see below). `epub/passages.py` auto-detects `.bin/pandoc`
if present and falls back to `PATH` otherwise — no code change needed either way.

Confirm: `pandoc --version` → should print `pandoc 3.x`.

**Python environment:**

```bash
cd ingestion
uv sync                       # installs main deps + the pytest dev group in one shot
# or, without uv:
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
pip install pytest            # dev-only; not picked up by plain pip from [dependency-groups]
```

**Verify:**

```bash
uv run ingestion ingest books/<sample>.epub
# or: ingestion ingest books/<sample>.epub   (venv activated)
```

## Demo

A sample EPUB and its already-ingested output JSON live in `books/` for reference. Running

```bash
uv run ingestion ingest "books/<sample>.epub"
```

writes `books/<slug>.json` plus `books/covers/<slug>.<ext>` and `books/images/<slug>/*` for any
extracted images — ingest the sample yourself and diff your output against the checked-in JSON
to confirm the pipeline round-trips cleanly on a fresh setup.

## Audiobook generation

The actual requirement is narrow: generate audiobooks **fast** and **locally**, then publish the
audio + updated book JSON to Supabase. No TTS engine is wired into `tts/base.py`'s `TTSEngine`
Protocol yet — that's an open build, not a port of something already working.

One candidate worth evaluating first: **Kokoro**, via a local MLX-based server
(`kokoro-mlx/`, sibling to this repo in the `platform` monorepo, not part of this repo). It
speaks the same `/dev/captioned_speech` shape as the Docker `kokoro-fastapi` CPU backend it's
meant to replace, and on Apple Silicon gets roughly ~11–22x realtime vs. the Docker path running
at roughly realtime under load — the speed number is why it's worth a look, not a mandate to use
it. It's Apple Silicon + macOS 13.5+ only (a hard MLX runtime check), so it won't run on every
dev/deploy target as-is; whether it's the right choice for this service or just one input into
that choice is TODO 2.

## Publishing to Supabase

`output.py` already has the seam for this (local disk today, Supabase later) — implementing it
is TODO 3. Expected shape:

One bucket (`library`), objects prefixed by kind:

- `books/<slug>.json` — the published `BookDocument`
- `covers/<slug>.<ext>`
- `images/<slug>/<file>`
- `audio/<slug>/<sectionId>.mp3`
- `books/index.json` — flat list of published slugs, so anything reading the library can list
  what's available without needing a Storage API key just to call `list()` on a public bucket

The published JSON is not expected to be a byte-copy of the local file: every `metadata.cover`,
image `src`, and audio track `src` needs to resolve to an absolute Supabase CDN URL, not a local
relative path, before upload — local and published JSON are allowed to differ this way.

Upload order matters: assets before the book JSON, so the JSON never goes live pointing at an
asset that isn't there yet.

Needs `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY` (service-role — uploads only, never
exposed to anything client-facing).

## Substack ingestion — new, undesigned

Goal: ingest MAE's Substack posts, produce the same two artifacts a book gets (content JSON +
generated narration), and publish them so the app can serve a post the same way it serves a
book. No parser or schema exists yet for this — see TODO 4.

## TODOs for the engineer

1. **PDF ingestion**, done properly — not just EPUB. New parser producing the same
   `Section`/`Passage`/`Note`/`Mark` shapes `epub/` does. Pandoc can read PDF too, but PDF has no
   reliable structural markup the way EPUB's HTML does — expect this to need real extraction
   work (layout/column detection, heading inference), not a one-line
   `pypandoc.convert_file(to="json", format="pdf")` swap.
2. **Implement `TTSEngine`** (`tts/base.py`) — pick and integrate a TTS approach that generates
   audiobooks fast and runs locally (not a hosted per-request API), then wire `ingestion narrate
   <slug>` to call it and write `SectionAudio` back onto the book JSON. Kokoro (see "Audiobook
   generation" above) is a reasonable starting candidate, not a requirement.
3. **Publish generated audio + book JSON to Supabase Storage**, the CDN the app team reads from
   — see "Publishing to Supabase" above for the expected bucket layout.
4. **Ingest MAE's Substack posts** the same way books are ingested: a parser (from the post's
   HTML/RSS export) into JSON, reusing the `Section`/`Passage`/`Mark` primitives already in the
   schema, then narrated and published through the same TTS (#2) and Supabase (#3) paths so the
   app can serve a post exactly like it serves a book.

## Timeline

2 weeks.
