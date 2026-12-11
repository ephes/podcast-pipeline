from __future__ import annotations

import errno
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.transcript_chunker import DEFAULT_LIMITS

from .golden_utils import assert_workspace_matches_golden


def test_cli_summarize_dry_run_writes_artifacts(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = tmp_path / "workspace"
    fixture_dir = Path(__file__).resolve().parent / "fixtures" / "pp_068"
    transcript = fixture_dir / "transcript.txt"

    result = runner.invoke(
        app,
        [
            "summarize",
            "--dry-run",
            "--workspace",
            str(workspace),
            "--episode-id",
            "ep_068",
            "--transcript",
            str(transcript),
        ],
    )

    assert result.exit_code == 0, result.stdout
    assert (workspace / "episode.yaml").exists()
    assert (workspace / "state.json").exists()
    assert (workspace / "transcript" / "transcript.txt").exists()

    chunk_summary = workspace / "summaries" / "chunks" / "chunk_0001.summary.json"
    assert chunk_summary.exists()
    loaded = json.loads(chunk_summary.read_text(encoding="utf-8"))
    assert loaded["chunk_id"] == 1
    assert loaded["summary_markdown"].strip()

    assert (workspace / "summaries" / "episode" / "episode_summary.json").exists()
    assert (workspace / "summaries" / "episode" / "episode_summary.md").exists()
    assert (workspace / "summaries" / "episode" / "episode_summary.html").exists()

    golden = Path(__file__).resolve().parent / "golden" / "summarize_pp_068_dry_run"
    assert_workspace_matches_golden(workspace=workspace, golden=golden)


def test_summarize_refused_source_leaves_target_available(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    source = tmp_path / "input.txt"
    args = ["summarize", "--dry-run", "--workspace", str(workspace), "--transcript", str(source)]
    for invalid in (b"\xff", b"x" * (DEFAULT_LIMITS.source_bytes + 1)):
        source.write_bytes(invalid)
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 1
        assert "UTF-8" in result.output
        assert not workspace.exists()
        assert list(tmp_path.iterdir()) == [source]

    source.write_bytes("Grüße\r\n".encode())
    assert CliRunner().invoke(app, args).exit_code == 0
    assert (workspace / "transcript/transcript.txt").read_bytes() == source.read_bytes()
    assert CliRunner().invoke(app, args).exit_code == 2


def test_summarize_preserves_directory_created_during_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from podcast_pipeline.entrypoints import summarize_demo

    workspace = tmp_path / "workspace"
    source = tmp_path / "input.txt"
    source.write_text("test")
    write_summary = summarize_demo.write_episode_summary_artifacts

    def occupy(**kwargs: Any) -> None:
        write_summary(**kwargs)
        workspace.mkdir()

    monkeypatch.setattr(summarize_demo, "write_episode_summary_artifacts", occupy)
    result = CliRunner().invoke(
        app, ["summarize", "--dry-run", "--workspace", str(workspace), "--transcript", str(source)]
    )
    assert result.exit_code == 2
    assert "workspace already exists" in result.output
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize("command", ["summarize", "draft"])
@pytest.mark.parametrize("failure", [OSError(errno.EINVAL, "unsupported flag"), AttributeError("renameat2")])
def test_unsupported_publication_reports_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, failure: Exception
) -> None:
    from podcast_pipeline.entrypoints import workspace_import

    def unsupported(source: Path, target: Path) -> None:
        raise failure

    monkeypatch.setattr(workspace_import, "_rename_new_directory", unsupported)
    workspace = tmp_path / "workspace"
    source = tmp_path / "input.txt"
    source.write_text("test")
    args = [command, "--workspace", str(workspace), "--transcript", str(source)]
    if command == "summarize":
        args.append("--dry-run")
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2
    assert "local filesystem" in result.output
    assert list(tmp_path.iterdir()) == [source]
