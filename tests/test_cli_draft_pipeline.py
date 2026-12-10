from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from podcast_pipeline.agent_runners import AgentRunnerError
from podcast_pipeline.domain.models import AssetKind
from podcast_pipeline.entrypoints.cli import app


def _fixture_dir() -> Path:
    return Path(__file__).resolve().parent / "fixtures" / "pp_068"


@pytest.mark.parametrize("count", [0, 11])
def test_cli_draft_rejects_candidate_count_at_parse_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    from podcast_pipeline.entrypoints import draft_pipeline

    def unexpected(**kwargs: object) -> None:
        pytest.fail("draft pipeline started")

    monkeypatch.setattr(draft_pipeline, "run_draft_pipeline", unexpected)
    workspace = tmp_path / "workspace"
    result = CliRunner().invoke(app, ["draft", "--workspace", str(workspace), "--candidates", str(count)])
    assert result.exit_code == 2
    assert "--candidates" in result.output
    assert not workspace.exists()


@pytest.mark.parametrize("count", [1, 10])
def test_cli_draft_dry_run_writes_pipeline_artifacts(tmp_path: Path, count: int) -> None:
    runner = CliRunner()
    workspace = tmp_path / "workspace"

    result = runner.invoke(
        app,
        [
            "draft",
            "--dry-run",
            "--workspace",
            str(workspace),
            "--episode-id",
            "ep_068",
            "--transcript",
            str(_fixture_dir() / "transcript.txt"),
            "--chapters",
            str(_fixture_dir() / "chapters.txt"),
            "--candidates",
            str(count),
        ],
    )

    assert result.exit_code == 0, result.stdout
    assert (workspace / "episode.yaml").exists()
    assert (workspace / "state.json").exists()
    assert (workspace / "transcript" / "transcript.txt").exists()
    assert (workspace / "transcript" / "chapters.txt").exists()
    assert (workspace / "transcript" / "chunks" / "chunk_0001.txt").exists()
    assert (workspace / "summaries" / "chunks" / "chunk_0001.summary.json").exists()
    assert (workspace / "summaries" / "episode" / "episode_summary.json").exists()
    assert (workspace / "summaries" / "episode" / "episode_summary.md").exists()
    assert (workspace / "summaries" / "episode" / "episode_summary.html").exists()

    for kind in AssetKind:
        asset_dir = workspace / "copy" / "candidates" / kind.value
        assert asset_dir.exists()
        assert len(list(asset_dir.glob("candidate_*.json"))) == count
        assert len(list(asset_dir.glob("candidate_*.md"))) == count
        assert len(list(asset_dir.glob("candidate_*.html"))) == count


def test_cli_draft_reports_agent_cli_timeout_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("agents:\n  drafter:\n    command: sleep\n    args: ['30']\n", encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config_path))
    monkeypatch.delenv("PODCAST_PIPELINE_AGENT_TIMEOUT", raising=False)

    result = CliRunner().invoke(
        app,
        [
            "draft",
            "--workspace",
            str(tmp_path / "workspace"),
            "--transcript",
            str(_fixture_dir() / "transcript.txt"),
            "--timeout",
            "0.3",
        ],
    )

    assert result.exit_code == 1
    assert "Drafter CLI timed out after 0.3 s" in result.output
    assert not isinstance(result.exception, AgentRunnerError)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("value", ["inf", "nan", "0", "-1"])
def test_cli_draft_rejects_invalid_timeout_before_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, dry_run: bool
) -> None:
    import subprocess

    config = tmp_path / "config.yaml"
    config.write_text("agents:\n  drafter:\n    command: sleep\n    args: ['30']\n")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config))
    launched = False

    def forbidden(*args: object, **kwargs: object) -> None:
        nonlocal launched
        launched = True
        raise AssertionError("child launched")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    result = CliRunner().invoke(
        app,
        [
            "draft",
            "--workspace",
            str(tmp_path / "workspace"),
            "--transcript",
            str(_fixture_dir() / "transcript.txt"),
            "--timeout",
            value,
        ]
        + (["--dry-run"] if dry_run else []),
    )
    assert result.exit_code != 0
    assert "timeout" in result.output.lower()
    assert not launched
    assert not (tmp_path / "workspace").exists()


def test_cli_draft_reports_ambiguous_chunk_backups_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from podcast_pipeline.transcript_chunker import ChunkRecoveryError
    from podcast_pipeline.workspace_store import EpisodeWorkspaceStore

    config_path = tmp_path / "config.yaml"
    config_path.write_text("agents:\n  drafter:\n    command: 'false'\n", encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config_path))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = EpisodeWorkspaceStore(workspace)
    store.write_episode_yaml({"episode_id": "ep"})
    transcript_dir = store.layout.transcript_dir
    transcript_dir.mkdir(parents=True)
    (transcript_dir / "transcript.txt").write_text("one two three\n", encoding="utf-8")
    for name in (".chunks-previous-a", ".chunks-previous-b"):
        (transcript_dir / name).mkdir()

    result = CliRunner().invoke(app, ["draft", "--workspace", str(workspace)])

    assert result.exit_code == 1
    assert "Error: Ambiguous chunk backups" in result.output
    assert not isinstance(result.exception, ChunkRecoveryError)
    assert (transcript_dir / ".chunks-previous-a").is_dir()
    assert (transcript_dir / ".chunks-previous-b").is_dir()


def test_cli_draft_reports_transcript_change_during_staging_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from podcast_pipeline import transcript_chunker
    from podcast_pipeline.workspace_store import EpisodeWorkspaceStore

    config_path = tmp_path / "config.yaml"
    config_path.write_text("agents:\n  drafter:\n    command: 'false'\n", encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config_path))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = EpisodeWorkspaceStore(workspace)
    store.write_episode_yaml({"episode_id": "ep"})
    source = store.layout.transcript_dir / "transcript.txt"
    source.parent.mkdir(parents=True)
    source.write_text("one two three\n", encoding="utf-8")
    write = Path.write_bytes

    def change(path: Path, data: bytes) -> int:
        result = write(path, data)
        if path.name == "complete.json":
            write(source, b"changed after staging\n")
        return result

    monkeypatch.setattr(Path, "write_bytes", change)
    result = CliRunner().invoke(app, ["draft", "--workspace", str(workspace)])

    assert result.exit_code == 1
    assert "Error: Transcript changed while staging chunks" in result.output
    assert not isinstance(result.exception, transcript_chunker.ChunkSourceChangedError)
    assert not store.layout.transcript_chunks_dir.exists()


def test_cli_draft_refuses_long_chapters_before_drafter_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    import podcast_pipeline.summarization_llm as summarization_llm
    from podcast_pipeline.domain.intermediate_formats import EpisodeSummary

    config_path = tmp_path / "config.yaml"
    config_path.write_text("agents:\n  drafter:\n    command: 'false'\n", encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config_path))
    monkeypatch.setattr(
        summarization_llm,
        "run_llm_summarization",
        lambda **_: EpisodeSummary(summary_markdown="Summary"),
    )

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("drafter launched")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    chapters = tmp_path / "chapters.txt"
    chapters.write_text("".join(f"{i:02d}:00 Chapter {i}\n\n" for i in range(201)), encoding="utf-8")

    result = CliRunner().invoke(
        app,
        [
            "draft",
            "--workspace",
            str(tmp_path / "workspace"),
            "--transcript",
            str(_fixture_dir() / "transcript.txt"),
            "--chapters",
            str(chapters),
        ],
    )

    assert result.exit_code == 1, result.output
    assert "Error: Supplemental episode context exceeds 200 items" in result.output
    assert not (tmp_path / "workspace" / "copy" / "candidates").exists()


def test_cli_review_reports_oversized_context_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import subprocess

    import yaml

    from podcast_pipeline.prompting import PromptInputError

    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "agents:\n  creator:\n    command: 'false'\n  reviewer:\n    command: 'false'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config_path))

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("agent launched")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    workspace = tmp_path / "workspace"
    summary_dir = workspace / "summaries" / "episode"
    summary_dir.mkdir(parents=True)
    (summary_dir / "episode_summary.json").write_text(
        json.dumps({"summary_markdown": "Summary", "key_points": [f"Point {i}" for i in range(201)]}),
        encoding="utf-8",
    )
    (workspace / "episode.yaml").write_text(yaml.safe_dump({"episode_id": "ep"}), encoding="utf-8")
    state = {"episode_id": "ep", "root_dir": str(workspace)}
    (workspace / "state.json").write_text(json.dumps(state), encoding="utf-8")

    result = CliRunner().invoke(app, ["review", "--workspace", str(workspace), "--episode-id", "ep"])

    assert result.exit_code == 1, result.output
    assert "Review stopped: Supplemental episode context exceeds 200 items" in result.output
    assert not isinstance(result.exception, PromptInputError)
    assert not (workspace / "copy" / "protocol").exists()
