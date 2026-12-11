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


def test_dry_draft_uses_chapters_validated_before_summarization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    from podcast_pipeline.entrypoints import draft_pipeline

    workspace = tmp_path / "workspace"
    source = tmp_path / "chapters.txt"
    source.write_bytes(b"\xff")
    args = [
        "draft",
        "--dry-run",
        "--workspace",
        str(workspace),
        "--transcript",
        str(_fixture_dir() / "transcript.txt"),
        "--chapters",
        str(source),
        "-n",
        "1",
    ]
    assert CliRunner().invoke(app, args).exit_code == 2
    assert not workspace.exists()
    valid = b"00:00 Initial chapter\r\n"
    source.write_bytes(valid)
    summarize = draft_pipeline.run_summarize_demo

    def change_source(**kwargs: Any) -> None:
        source.write_bytes(b"\xff")
        summarize(**kwargs)

    monkeypatch.setattr(draft_pipeline, "run_summarize_demo", change_source)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert (workspace / "transcript/chapters.txt").read_bytes() == valid
    [description] = (workspace / "copy/candidates/description").glob("*.md")
    assert "Initial chapter" in description.read_text()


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


@pytest.mark.parametrize("configured", ["transcript/chapters.txt", "editorial.txt"])
@pytest.mark.parametrize("failure", ["utf8", "lines", "bytes", "yaml"])
def test_failed_chapter_import_preserves_workspace_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str, failure: str
) -> None:
    from podcast_pipeline import drafter_runner, workspace_store
    from tests.test_draft_pipeline import _FakeRunner

    store = workspace_store.EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "test", "inputs": {"chapters": configured}})
    canonical = store.layout.transcript_dir / "chapters.txt"
    canonical.parent.mkdir()
    canonical.write_bytes(b"00:00 Canonical chapter\r\n")
    (tmp_path / configured).write_bytes(b"00:00 Selected chapter\r\n")
    (canonical.parent / "transcript.txt").write_text("Transcript for a synthetic episode.")
    preserved = {path: path.read_bytes() for path in [canonical, tmp_path / configured, store.layout.episode_yaml]}
    runner = _FakeRunner()
    monkeypatch.setattr(drafter_runner, "DrafterCliRunner", lambda **kwargs: runner)
    source = tmp_path / "source.txt"
    valid = b"00:00 Corrected chapter\r\n"
    source.write_bytes({"utf8": b"\xff", "lines": b"\n" * 201, "bytes": b"x" * (1024**2 + 1), "yaml": valid}[failure])
    args = ["draft", "--workspace", str(tmp_path), "--chapters", str(source), "-n", "1"]

    with monkeypatch.context() as patch:
        if failure == "yaml":
            write = workspace_store._atomic_write_text

            def fail_after_yaml_replace(path: Path, text: str) -> None:
                write(path, text)
                if path == store.layout.episode_yaml:
                    raise OSError("chapter metadata save failed")

            patch.setattr(workspace_store, "_atomic_write_text", fail_after_yaml_replace)
        result = CliRunner().invoke(app, args)
    if failure == "yaml":
        assert isinstance(result.exception, OSError) and "chapter metadata save failed" in str(result.exception)
    else:
        assert result.exit_code == 2 and "chapters" in result.output.lower()
    assert runner.call_count == 0
    assert {path: path.read_bytes() for path in preserved} == preserved

    source.write_bytes(valid)
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert any("Corrected chapter" in prompt for prompt in runner.prompts)
    assert store.read_episode_yaml()["inputs"]["chapters"] == "transcript/chapters.txt"
    assert canonical.read_bytes() == valid


def test_draft_checks_configured_chapters_before_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from podcast_pipeline import drafter_runner
    from podcast_pipeline.workspace_store import EpisodeWorkspaceStore
    from tests.test_draft_pipeline import _FakeRunner

    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "ep", "inputs": {"chapters": "editorial.txt"}})
    store.layout.transcript_dir.mkdir()
    (store.layout.transcript_dir / "transcript.txt").write_text("Transcript.")
    (tmp_path / "editorial.txt").write_bytes(b"\xff")
    runner = _FakeRunner()
    monkeypatch.setattr(drafter_runner, "DrafterCliRunner", lambda **kwargs: runner)
    result = CliRunner().invoke(app, ["draft", "--workspace", str(tmp_path)])
    assert result.exit_code == 2 and "chapters" in result.output.lower()
    assert runner.call_count == 0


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


@pytest.mark.parametrize("change", ["none", "timeout", "prompt", "drafter", "count", "fresh"])
def test_resume_interrupted_asset_draft(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from typing import Any

    from podcast_pipeline import asset_candidates_llm, drafter_runner
    from podcast_pipeline.domain.models import Candidate, EpisodeWorkspace
    from podcast_pipeline.pick_core import save_custom_selection
    from podcast_pipeline.workspace_store import EpisodeWorkspaceStore
    from tests.test_draft_pipeline import _FakeRunner

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = EpisodeWorkspaceStore(workspace)
    store.write_episode_yaml({"episode_id": "ep"})
    save_custom_selection(
        store=store,
        workspace=EpisodeWorkspace(episode_id="ep", root_dir=str(workspace)),
        asset_id="description",
        candidates=[],
        text="My edited copy",
    )
    selected = store.layout.copy_selected_dir / "description.md"
    state = store.layout.state_json.read_bytes()
    config = tmp_path / "config.yaml"
    config.write_text("agents: {drafter: {command: fake}}")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config))
    kinds = [kind.value for kind in AssetKind]
    fake = _FakeRunner()
    calls: list[str] = []
    fail = True

    def run(prompt: str) -> dict[str, Any]:
        response = fake.run(prompt)
        if "candidates" in response:
            asset = response["candidates"][0]["asset_id"]
            calls.append(asset)
            if fail and asset == kinds[-1]:
                raise AgentRunnerError("late failure")
        return response

    monkeypatch.setattr(drafter_runner.DrafterCliRunner, "run", lambda self, prompt: run(prompt))
    args = ["draft", "--workspace", str(workspace), "-n", "1"]
    cli = CliRunner()
    first = cli.invoke(app, [*args, "--transcript", str(_fixture_dir() / "transcript.txt")])
    assert first.exit_code == 1 and "late failure" in first.output, first.exception
    assert calls == kinds
    assert not list(workspace.glob("copy/candidates/*/*.json"))

    fail = False
    calls.clear()
    if change == "prompt":
        monkeypatch.setitem(asset_candidates_llm._ASSET_GUIDANCE, "description", "Changed instructions")
    elif change == "drafter":
        config.write_text("agents: {drafter: {command: other}}")
    elif change == "count":
        args[-1] = "2"
        fake.candidates_per_asset = 2
    retry = args if change == "fresh" else [*args, "--resume"]
    if change == "timeout":
        retry = [*retry, "--timeout", "1234"]
    # Interrupt publication after the first candidate has reached the picker.
    publish = store.write_candidate

    def interrupted(self: EpisodeWorkspaceStore, candidate: Candidate, *, immutable: bool) -> Path:
        publish(candidate, immutable=immutable)
        raise OSError("publication interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(EpisodeWorkspaceStore, "write_candidate", interrupted)
        partial = cli.invoke(app, retry)
        assert isinstance(partial.exception, OSError)
    expected = {"none": [kinds[-1]], "timeout": [kinds[-1]], "prompt": ["description", kinds[-1]]}.get(change, kinds)
    assert calls == expected
    [published] = workspace.glob("copy/candidates/*/*.json")
    calls.clear()
    result = cli.invoke(app, [*args, "--resume"])
    assert result.exit_code == 0, result.exception
    assert not calls and published.is_file()
    for kind in kinds:
        assert len(list(workspace.glob(f"copy/candidates/{kind}/*.json"))) == fake.candidates_per_asset
    assert selected.read_text().strip() == "My edited copy"
    assert store.layout.state_json.read_bytes() == state


@pytest.mark.parametrize("existing", [True, False])
def test_resume_without_pending_draft_leaves_inputs_intact(tmp_path: Path, existing: bool) -> None:
    workspace = tmp_path / "workspace"
    yaml_text = "episode_id: original\nhosts: [Original]\n"
    if existing:
        workspace.mkdir()
        (workspace / "episode.yaml").write_text(yaml_text)
    result = CliRunner().invoke(
        app,
        [
            "draft",
            "--resume",
            "--workspace",
            str(workspace),
            "--host",
            "Replacement",
            "--transcript",
            str(_fixture_dir() / "transcript.txt"),
        ],
    )
    assert result.exit_code == 1 and "No interrupted candidate generation" in result.output, result.exception
    if existing:
        assert sorted(p.name for p in workspace.iterdir()) == ["episode.yaml"]
        assert (workspace / "episode.yaml").read_text() == yaml_text
    else:
        assert not workspace.exists()
