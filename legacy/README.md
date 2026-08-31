# Legacy pipeline (archived)

The original pandoc-based EPUB pipeline, retired 2026-08-28 in favor of
`src/ingestion/epubparser/` (html5lib, no pandoc). Kept for reference only —
these modules are **not importable** from the `ingestion` package anymore and
their tests are not collected.

Why it was replaced: TOC fragments were discarded, so books whose TOC
addressed sub-headings inside one file re-parsed that file once per entry
(8.7x content duplication on real books); Part grouping nodes stole their
first chapter's title; and pandoc's HTML reader silently dropped content
(titlepages, endnote regions, tables containing stray anchors). The v2
parser resolves all of these and runs ~40x faster; `tools/compare_pipelines.py`
holds the parity harness used for the cutover.

The vendored pandoc binary (`.bin/pandoc`) and its installer package were
deleted; restore pandoc manually if you ever need to run this code again.
