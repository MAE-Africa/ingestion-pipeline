"""CLI entrypoint. `ingest` is implemented; `narrate`/`embed` exist as commands
already but raise NotImplementedError until an engine is registered — see
ingestion.md's TTS/embeddings interface sections.
"""

from __future__ import annotations

import typer

from . import ingest as ingest_module
from .embeddings.base import get_engine as get_embedding_engine
from .tts.base import get_engine as get_tts_engine

app = typer.Typer(help="Ominira book ingestion: epub -> BookDocument JSON, narration, embeddings.")


@app.command()
def ingest(
    epub_path: str,
    slug: str = typer.Option(None, help="Override the slug derived from the filename."),
    dry_run: str = typer.Option(
        None, "--dry-run", help="Publish to this local directory instead of Supabase."
    ),
) -> None:
    """Parse an EPUB and publish the BookDocument JSON and assets."""
    ingest_module.run(epub_path, slug, dry_run_dir=dry_run)


@app.command()
def narrate(slug: str) -> None:
    """Generate narration for an already-ingested book. Not implemented yet."""
    try:
        get_tts_engine()
    except NotImplementedError as err:
        typer.echo(str(err), err=True)
        raise typer.Exit(1) from err


@app.command()
def embed(slug: str) -> None:
    """Generate embeddings for an already-ingested book. Not implemented yet."""
    try:
        get_embedding_engine()
    except NotImplementedError as err:
        typer.echo(str(err), err=True)
        raise typer.Exit(1) from err


if __name__ == "__main__":
    app()
