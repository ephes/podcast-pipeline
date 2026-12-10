from __future__ import annotations

from pathlib import Path

import typer

from podcast_pipeline.rss_examples import (
    RssExamplesError,
    fetch_rss_examples,
    read_rss_examples,
    safe_rss_source,
    write_rss_examples_jsonl,
)


def run_rss_examples(
    *,
    feed_url: str,
    feed_file: Path | None = None,
    feed_charset: str | None = None,
    output: Path,
    limit: int,
    timeout_seconds: float,
) -> None:
    if not feed_url.strip():
        raise typer.BadParameter("feed_url must be non-empty")
    if limit < 1:
        raise typer.BadParameter("limit must be >= 1")
    if timeout_seconds <= 0:
        raise typer.BadParameter("timeout_seconds must be > 0")

    try:
        if feed_file is None:
            if feed_charset is not None:
                raise typer.BadParameter("--feed-charset requires --feed-file")
            examples = fetch_rss_examples(feed_url=feed_url, limit=limit, timeout_seconds=timeout_seconds)
        else:
            feed_file = feed_file.expanduser()
            output = output.expanduser()
            # Compare resolved paths even when neither file exists yet, and file identity when both do.
            resolved: list[Path] = []
            for path in (feed_file, output):
                try:
                    resolved.append(path.resolve())
                except (OSError, RuntimeError) as exc:
                    raise RssExamplesError(f"Cannot resolve path: {path}") from exc
            same_path = resolved[0] == resolved[1]
            if same_path or (output.exists() and feed_file.exists() and feed_file.samefile(output)):
                raise RssExamplesError("RSS input and output must be different files.")
            examples = read_rss_examples(feed_file, feed_url=feed_url, limit=limit, charset=feed_charset)
        written = write_rss_examples_jsonl(examples=examples, output_path=output)
    except RssExamplesError as exc:
        raise typer.BadParameter(str(exc)) from exc

    typer.echo(f"RSS feed: {safe_rss_source(feed_url)}")
    typer.echo(f"Episodes: {written}")
    typer.echo(f"Output: {output.expanduser().resolve()}")
