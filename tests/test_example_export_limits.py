import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from podcast_pipeline import cms_examples, example_corpus
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.few_shot_selector import load_few_shot_records


@pytest.mark.parametrize("source", ["rss", "cms"])
@pytest.mark.parametrize("boundary", ["line", "file", "count"])
def test_export_cli_enforces_reader_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, boundary: str
) -> None:
    url = "https://example.test/episodes"
    output = tmp_path / "examples.jsonl"
    feed = tmp_path / "feed.xml"
    args = [f"{source}-examples", "--output", str(output)]
    if source == "rss":
        args += ["--feed-file", str(feed), "--feed-url", url]
    else:
        args += ["--api-url", url]

    def supply(suffix: str, *, third: bool = False) -> None:
        # GUID and slug occur once in the JSONL line. Each ASCII padding byte
        # therefore moves the boundary by exactly one byte for either exporter.
        keys = ["first", 'Grüße"\\' + suffix]
        if third:
            keys.append("third")
        if source == "rss":
            items = "".join(
                f"<item><title>A</title><description>Notes</description><guid>{key}</guid></item>" for key in keys
            )
            feed.write_text(f"<rss><channel>{items}</channel></rss>", encoding="utf-8")
        else:
            body = json.dumps(
                [{"title": "A", "description": "Notes", "slug": key, "id": i} for i, key in enumerate(keys, 1)]
            ).encode()
            monkeypatch.setattr(
                cms_examples, "_read_cms_response", lambda client, request, byte_limit, cookie_jars: (body, request)
            )

    runner = CliRunner()
    supply("")
    assert runner.invoke(app, args).exit_code == 0
    initial = output.read_bytes()
    lines = initial.splitlines(keepends=True)
    suffix = ""
    if boundary == "line":
        suffix = "x" * (example_corpus.MAX_CORPUS_LINE_BYTES - len(lines[1]))
        diagnostic = f"Record 2 exceeds the line limit of {example_corpus.MAX_CORPUS_LINE_BYTES} bytes"
    elif boundary == "file":
        monkeypatch.setattr(example_corpus, "MAX_CORPUS_BYTES", len(initial))
        diagnostic = f"Record 2 exceeds the corpus limit of {len(initial)} bytes"
    else:
        monkeypatch.setattr(example_corpus, "MAX_CORPUS_RECORDS", 2)
        diagnostic = "Record 3 exceeds the corpus limit of 2 records"

    supply(suffix)
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert len(load_few_shot_records(output)) == 2
    accepted = output.read_bytes()
    assert len(accepted) == len(initial) + len(suffix)
    supply(suffix if boundary == "count" else suffix + "x", third=boundary == "count")
    result = runner.invoke(app, args)
    assert result.exit_code == 2, result.output
    assert diagnostic in result.output
    assert output.read_bytes() == accepted
