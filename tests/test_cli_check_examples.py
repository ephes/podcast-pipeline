from pathlib import Path

import pytest
from typer.testing import CliRunner

from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.few_shot_selector import MAX_CORPUS_LINE_BYTES


def test_check_examples_counts_loaded_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = Path("examples.jsonl")
    path.write_text(
        '{"id":"intro","input":"A","output":"B"}\n\n'
        '{"id":"intro","user":"C","assistant":"D"}\n'
        '{"user":"E","assistant":"F"}\n',
        encoding="utf-8",
    )
    result = CliRunner().invoke(app, ["check-examples", str(path)])
    assert result.exit_code == 0
    assert result.stdout.strip() == "Valid records: 3; unique example IDs: 2"
    assert list(tmp_path.iterdir()) == [tmp_path / path]


@pytest.mark.parametrize(
    ("last_line", "diagnostic"),
    [
        (b'{"input":"private"', "Invalid JSONL record at line 3 (JSON/record admission)."),
        (b'{"input":"private"}', "Invalid JSONL record at line 3 (input/output must both be strings)."),
        (b"\xff", "Invalid JSONL record at line 3 (JSON/record admission)."),
        (b"x" * (MAX_CORPUS_LINE_BYTES + 1), "Few-shot corpus byte/line limit exceeded at line 3"),
    ],
    ids=["json", "field-pair", "utf8", "line-limit"],
)
def test_check_examples_rejects_bad_last_line(tmp_path: Path, last_line: bytes, diagnostic: str) -> None:
    path = tmp_path / "examples.jsonl"
    path.write_bytes(b'{"input":"private","output":"private"}\n\n' + last_line)
    result = CliRunner().invoke(app, ["check-examples", str(path)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.strip() == f"Error: {diagnostic}"
