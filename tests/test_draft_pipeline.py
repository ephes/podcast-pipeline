from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from podcast_pipeline.domain.intermediate_formats import EpisodeSummary
from podcast_pipeline.domain.models import AssetKind
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.entrypoints.draft_pipeline import (
    _clear_stale_artifacts_unlocked,
    _ingest_transcript,
    run_draft_pipeline,
)
from podcast_pipeline.summarization_stub import StubSummarizerConfig
from podcast_pipeline.summary_artifacts import write_episode_summary_artifacts
from podcast_pipeline.transcript_chunker import (
    DEFAULT_LIMITS,
    ChunkerConfig,
    discover_complete_chunk_ids,
    write_transcript_chunks,
)
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore


def _make_workspace(tmp_path: Path) -> EpisodeWorkspaceStore:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "test"})
    return store


def test_discover_chunk_ids_empty(tmp_path: Path) -> None:
    store = _make_workspace(tmp_path)
    assert discover_complete_chunk_ids(store.layout) == []


def test_discover_chunk_ids_finds_existing(tmp_path: Path) -> None:
    store = _make_workspace(tmp_path)
    chunks_dir = store.layout.transcript_chunks_dir
    chunks_dir.mkdir(parents=True)
    (chunks_dir / "chunk_0001.txt").write_text("hello\n")
    (chunks_dir / "chunk_0002.txt").write_text("world\n")
    assert discover_complete_chunk_ids(store.layout) == []  # a legacy prefix has no completion manifest


def test_clear_stale_artifacts_removes_chunks_and_summaries(tmp_path: Path) -> None:
    store = _make_workspace(tmp_path)

    # Create chunks
    chunks_dir = store.layout.transcript_chunks_dir
    chunks_dir.mkdir(parents=True)
    (chunks_dir / "chunk_0001.txt").write_text("hello\n")

    # Create summaries
    summaries_dir = store.layout.summaries_dir
    chunk_summaries_dir = store.layout.chunk_summaries_dir
    chunk_summaries_dir.mkdir(parents=True)
    (chunk_summaries_dir / "chunk_0001.summary.json").write_text("{}\n")

    episode_dir = store.layout.episode_summary_dir
    episode_dir.mkdir(parents=True)
    (episode_dir / "episode_summary.json").write_text("{}\n")

    _clear_stale_artifacts_unlocked(store)

    assert not chunks_dir.exists()
    assert not summaries_dir.exists()


def test_ingest_transcript_clears_stale_and_copies(tmp_path: Path) -> None:
    store = _make_workspace(tmp_path)

    # Create existing stale chunks
    chunks_dir = store.layout.transcript_chunks_dir
    chunks_dir.mkdir(parents=True)
    (chunks_dir / "chunk_0001.txt").write_text("old chunk\n")

    # Create a source transcript
    source = tmp_path / "source_transcript.txt"
    source.write_text("new transcript content\n")

    _ingest_transcript(store=store, transcript=source)

    # Old chunks should be gone
    assert not chunks_dir.exists()

    # New transcript should be in place
    transcript_dest = store.layout.transcript_dir / "transcript.txt"
    assert transcript_dest.exists()
    assert transcript_dest.read_text() == "new transcript content\n"

    # episode.yaml should reference the new transcript
    episode_yaml = store.read_episode_yaml()
    inputs = episode_yaml.get("inputs", {})
    assert "transcript" in inputs


# ---------------------------------------------------------------------------
# End-to-end tests for run_draft_pipeline (non-dry-run) with fake runner
# ---------------------------------------------------------------------------


class _FakeRunner:
    """Fake DrafterCliRunner that returns canned responses based on prompt content."""

    def __init__(self, candidates_per_asset: int = 1) -> None:
        self.candidates_per_asset = candidates_per_asset
        self.call_count = 0
        self.prompts: list[str] = []

    def run(self, prompt_text: str) -> dict[str, Any]:
        self.call_count += 1
        self.prompts.append(prompt_text)
        # Chunk summary prompt
        if "Transcript chunk:" in prompt_text:
            return {
                "summary_markdown": "## Zusammenfassung\n\nStub\n",
                "bullets": ["punkt"],
                "entities": ["Entity"],
            }
        # Episode summary prompt
        if "Chunk summaries" in prompt_text:
            return {
                "summary_markdown": "# Episode\n\nStub episode\n",
                "key_points": ["key"],
                "topics": ["topic"],
            }
        # Asset candidates prompt
        if "Asset type:" in prompt_text:
            # Extract asset_id from prompt
            for line in prompt_text.splitlines():
                if line.startswith("Asset type:"):
                    asset_id = line.split(":", 1)[1].strip()
                    break
            else:
                asset_id = "unknown"
            return {
                "candidates": [
                    {"asset_id": asset_id, "content": "fake-slug" if asset_id == "slug" else f"fake {asset_id}"}
                    for _ in range(self.candidates_per_asset)
                ],
            }
        return {}


def _write_transcript_file(tmp_path: Path) -> Path:
    transcript = tmp_path / "transcript.txt"
    transcript.write_text(
        "Speaker 1: Hallo und willkommen.\n" * 20,
        encoding="utf-8",
    )
    return transcript


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("count", [0, 11])
def test_invalid_candidate_count_preserves_workspace(
    tmp_path: Path, dry_run: bool, existing: bool, count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from podcast_pipeline.entrypoints import draft_pipeline

    def unexpected(**kwargs: object) -> None:
        pytest.fail("draft started before validating count")

    monkeypatch.setattr(draft_pipeline, "run_llm_pipeline", unexpected)
    monkeypatch.setattr(draft_pipeline, "run_summarize_demo", unexpected)
    workspace = tmp_path / "workspace"
    if existing:
        _make_workspace(workspace)

    def snapshot() -> dict[Path, bytes | None]:
        return {p: p.read_bytes() if p.is_file() else None for p in workspace.rglob("*")}

    before = snapshot()
    with pytest.raises(ValueError, match="candidates_per_asset"):
        run_draft_pipeline(
            dry_run=dry_run,
            workspace=workspace,
            episode_id="ep",
            transcript=_write_transcript_file(tmp_path),
            chapters=None,
            candidates_per_asset=count,
            chunker_config=ChunkerConfig(),
            summarizer_config=StubSummarizerConfig(),
        )
    assert workspace.exists() == existing
    assert snapshot() == before


@pytest.mark.parametrize("count", [1, 10])
def test_run_draft_pipeline_non_dry_run_new_workspace(
    count: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full non-dry-run pipeline: new workspace, transcript → chunks → summary → candidates."""
    workspace = tmp_path / "ws"
    transcript = _write_transcript_file(tmp_path)
    fake_runner = _FakeRunner(count)

    # Patch DrafterCliRunner on the source module; run_llm_pipeline
    # imports it locally so patching the origin is sufficient.
    import podcast_pipeline.drafter_runner as dr_mod

    class _PatchedCliRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self, prompt_text: str) -> dict[str, Any]:
            return fake_runner.run(prompt_text)

    monkeypatch.setattr(dr_mod, "DrafterCliRunner", _PatchedCliRunner)

    run_draft_pipeline(
        dry_run=False,
        workspace=workspace,
        episode_id="test_ep",
        transcript=transcript,
        chapters=None,
        candidates_per_asset=count,
        chunker_config=ChunkerConfig(),
        summarizer_config=StubSummarizerConfig(),
        timeout_seconds=None,
    )

    store = EpisodeWorkspaceStore(workspace)

    # Episode summary should exist
    assert store.layout.episode_summary_json_path().exists()
    summary = json.loads(store.layout.episode_summary_json_path().read_text())
    assert "summary_markdown" in summary

    # Candidates should exist for each asset type
    for kind in AssetKind:
        candidates_dir = store.layout.copy_candidates_dir / kind.value
        assert candidates_dir.exists(), f"Missing candidates for {kind.value}"
        json_files = list(candidates_dir.glob("candidate_*.json"))
        assert len(json_files) == count

    # Runner was called: chunks + episode summary + 13 asset types
    assert fake_runner.call_count > 0


@pytest.mark.parametrize("cache_state", ["complete", "missing", "replaced", "invalid"])
def test_run_draft_pipeline_reuses_existing_summary(
    cache_state: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draft reuses the verified snapshot and regenerates incomplete caches."""
    import podcast_pipeline.asset_candidates_llm as candidates_module
    import podcast_pipeline.summary_artifacts as summary_module

    workspace = tmp_path / "ws"
    workspace.mkdir()

    store = EpisodeWorkspaceStore(workspace)
    store.write_episode_yaml({"episode_id": "test_ep"})

    # Pre-populate transcript and chunks
    transcript_dir = store.layout.transcript_dir
    transcript_dir.mkdir(parents=True)
    (transcript_dir / "transcript.txt").write_text("Hallo welt.\n")
    write_transcript_chunks(
        layout=store.layout, transcript_path=transcript_dir / "transcript.txt", config=ChunkerConfig()
    )
    existing = "# Existing\n\nAlready done\n"
    summary_path, _, html_path = write_episode_summary_artifacts(
        layout=store.layout,
        episode_summary=EpisodeSummary(
            summary_markdown=existing,
            key_points=["existing"],
            topics=["existing_topic"],
        ),
    )
    replacement = "unverified replacement"
    if cache_state == "missing":
        html_path.unlink()
    elif cache_state == "replaced":
        digest_file = summary_module.sha256_regular_file

        def replace_after_verification(path: Path, *, max_bytes: int) -> str:
            digest = digest_file(path, max_bytes=max_bytes)
            if path == html_path:
                staged = path.with_name("replacement.json")
                staged.write_text(EpisodeSummary(summary_markdown=replacement).model_dump_json(), encoding="utf-8")
                staged.replace(summary_path)
            return digest

        monkeypatch.setattr(summary_module, "sha256_regular_file", replace_after_verification)
    elif cache_state == "invalid":
        invalid = b"{}"
        summary_path.write_bytes(invalid)
        marker_path = summary_path.with_name("complete.json")
        marker = json.loads(marker_path.read_text())
        marker["files"][summary_path.name] = hashlib.sha256(invalid).hexdigest()
        marker_path.write_text(json.dumps(marker), encoding="utf-8")

    used_summaries: list[str] = []
    generate = candidates_module.generate_draft_candidates_llm

    def capture_summary(*, episode_summary: EpisodeSummary, **kwargs: Any) -> Any:
        used_summaries.append(episode_summary.summary_markdown)
        return generate(episode_summary=episode_summary, **kwargs)

    monkeypatch.setattr(candidates_module, "generate_draft_candidates_llm", capture_summary)

    fake_runner = _FakeRunner()

    import podcast_pipeline.drafter_runner as dr_mod

    class _PatchedCliRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self, prompt_text: str) -> dict[str, Any]:
            return fake_runner.run(prompt_text)

    monkeypatch.setattr(dr_mod, "DrafterCliRunner", _PatchedCliRunner)

    run_draft_pipeline(
        dry_run=False,
        workspace=workspace,
        episode_id="test_ep",
        transcript=None,
        chapters=None,
        candidates_per_asset=1,
        chunker_config=ChunkerConfig(),
        summarizer_config=StubSummarizerConfig(),
        timeout_seconds=None,
    )

    regenerated = cache_state in {"missing", "invalid"}
    expected = "# Episode\n\nStub episode\n" if regenerated else existing
    summary = json.loads(summary_path.read_text())
    assert summary["summary_markdown"] == (replacement if cache_state == "replaced" else expected)
    assert used_summaries == [expected]
    assert fake_runner.call_count == len(AssetKind) + (2 if regenerated else 0)


def test_run_draft_pipeline_transcript_override_invalidates_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Providing --transcript on an existing workspace clears stale chunks + summaries."""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    store = EpisodeWorkspaceStore(workspace)
    store.write_episode_yaml({"episode_id": "test_ep"})

    # Pre-populate old chunks and summary
    chunks_dir = store.layout.transcript_chunks_dir
    chunks_dir.mkdir(parents=True)
    (chunks_dir / "chunk_0001.txt").write_text("old content\n")
    summary_dir = store.layout.episode_summary_dir
    summary_dir.mkdir(parents=True)
    store.layout.episode_summary_json_path().write_text('{"old": true}\n')

    new_transcript = tmp_path / "new_transcript.txt"
    new_transcript.write_text("Speaker: Neuer Inhalt hier.\n" * 20)

    fake_runner = _FakeRunner()

    import podcast_pipeline.drafter_runner as dr_mod

    class _PatchedCliRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self, prompt_text: str) -> dict[str, Any]:
            return fake_runner.run(prompt_text)

    monkeypatch.setattr(dr_mod, "DrafterCliRunner", _PatchedCliRunner)

    run_draft_pipeline(
        dry_run=False,
        workspace=workspace,
        episode_id="test_ep",
        transcript=new_transcript,
        chapters=None,
        candidates_per_asset=1,
        chunker_config=ChunkerConfig(),
        summarizer_config=StubSummarizerConfig(),
        timeout_seconds=None,
    )

    # Summary should now be the LLM-generated one, not the old one
    summary = json.loads(store.layout.episode_summary_json_path().read_text())
    assert "old" not in summary
    assert "summary_markdown" in summary

    # Runner was called for chunks + episode summary + assets
    assert fake_runner.call_count > len(AssetKind)


def test_run_draft_pipeline_hosts_persisted_and_reused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hosts from --host are persisted to episode.yaml and reused on subsequent runs."""
    workspace = tmp_path / "ws"
    transcript = _write_transcript_file(tmp_path)
    fake_runner = _FakeRunner()

    import podcast_pipeline.drafter_runner as dr_mod

    class _PatchedCliRunner:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self, prompt_text: str) -> dict[str, Any]:
            return fake_runner.run(prompt_text)

    monkeypatch.setattr(dr_mod, "DrafterCliRunner", _PatchedCliRunner)

    # First run with --host flags
    run_draft_pipeline(
        dry_run=False,
        workspace=workspace,
        episode_id="test_ep",
        transcript=transcript,
        chapters=None,
        candidates_per_asset=1,
        chunker_config=ChunkerConfig(),
        summarizer_config=StubSummarizerConfig(),
        timeout_seconds=None,
        hosts=["Jochen", "Dominik"],
    )

    # Verify hosts persisted in episode.yaml
    store = EpisodeWorkspaceStore(workspace)
    episode_yaml = store.read_episode_yaml()
    assert episode_yaml["hosts"] == ["Jochen", "Dominik"]

    # Verify hosts appeared in summarization prompts
    chunk_prompts = [p for p in fake_runner.prompts if "Transcript chunk:" in p]
    assert len(chunk_prompts) > 0
    for prompt in chunk_prompts:
        assert "Jochen, Dominik" in prompt

    episode_prompts = [p for p in fake_runner.prompts if "Chunk summaries" in p]
    assert len(episode_prompts) > 0
    for prompt in episode_prompts:
        assert "Jochen, Dominik" in prompt

    # Verify hosts appeared in candidate prompts
    asset_prompts = [p for p in fake_runner.prompts if "Asset type:" in p]
    assert len(asset_prompts) > 0
    for prompt in asset_prompts:
        assert "Jochen, Dominik" in prompt

    # Second run WITHOUT --host flags (should fall back to episode.yaml)
    fake_runner2 = _FakeRunner()

    class _PatchedCliRunner2:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def run(self, prompt_text: str) -> dict[str, Any]:
            return fake_runner2.run(prompt_text)

    monkeypatch.setattr(dr_mod, "DrafterCliRunner", _PatchedCliRunner2)

    run_draft_pipeline(
        dry_run=False,
        workspace=workspace,
        episode_id="test_ep",
        transcript=None,
        chapters=None,
        candidates_per_asset=1,
        chunker_config=ChunkerConfig(),
        summarizer_config=StubSummarizerConfig(),
        timeout_seconds=None,
        hosts=None,  # not provided this time
    )

    # Hosts should still appear in prompts from episode.yaml fallback
    asset_prompts2 = [p for p in fake_runner2.prompts if "Asset type:" in p]
    assert len(asset_prompts2) > 0
    for prompt in asset_prompts2:
        assert "Jochen, Dominik" in prompt


def test_run_draft_pipeline_dry_run_persists_hosts(
    tmp_path: Path,
) -> None:
    """In dry-run mode, --host flags are still persisted to episode.yaml."""
    workspace = tmp_path / "ws"
    transcript = _write_transcript_file(tmp_path)

    run_draft_pipeline(
        dry_run=True,
        workspace=workspace,
        episode_id="test_ep",
        transcript=transcript,
        chapters=None,
        candidates_per_asset=1,
        chunker_config=ChunkerConfig(),
        summarizer_config=StubSummarizerConfig(),
        timeout_seconds=None,
        hosts=["Jochen", "Dominik"],
    )

    store = EpisodeWorkspaceStore(workspace)
    episode_yaml = store.read_episode_yaml()
    assert episode_yaml["hosts"] == ["Jochen", "Dominik"]


@pytest.mark.parametrize(
    "changes",
    [{}, {"max_tokens": 9}, {"overlap_tokens": 1}, {"boundary_lookback_tokens": 0}, {"min_tokens": 5}],
)
def test_requested_chunk_configuration_controls_summary_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: dict[str, int]
) -> None:
    import podcast_pipeline.drafter_runner as dr_mod

    store = _make_workspace(tmp_path)
    transcript = store.layout.transcript_dir / "transcript.txt"
    transcript.parent.mkdir()
    transcript.write_text("one two three four five six seven eight nine ten eleven twelve")
    original = dict(max_tokens=10, overlap_tokens=2, boundary_lookback_tokens=2, min_tokens=4)
    write_transcript_chunks(layout=store.layout, transcript_path=transcript, config=ChunkerConfig(**original))
    write_episode_summary_artifacts(
        layout=store.layout, episode_summary=EpisodeSummary(summary_markdown="STALE", key_points=["STALE"])
    )
    fake = _FakeRunner()
    monkeypatch.setattr(dr_mod, "DrafterCliRunner", lambda **kwargs: fake)
    requested = ChunkerConfig(**(original | changes))
    run_draft_pipeline(
        dry_run=False,
        workspace=tmp_path,
        episode_id="test",
        transcript=None,
        chapters=None,
        candidates_per_asset=1,
        chunker_config=requested,
        summarizer_config=StubSummarizerConfig(),
    )
    summaries = [prompt for prompt in fake.prompts if "Transcript chunk:" in prompt]
    assert bool(summaries) == bool(changes)
    candidate_prompts = [prompt for prompt in fake.prompts if "Asset type:" in prompt]
    assert candidate_prompts
    assert all(("STALE" not in prompt) == bool(changes) for prompt in candidate_prompts)
    manifest = json.loads((store.layout.transcript_chunks_dir / "complete.json").read_text())
    assert manifest["config"] == original | changes


@pytest.mark.parametrize("hosts", [["Host One", "Host Two"], None])
def test_dashboard_summary_uses_same_host_context_as_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hosts: list[str] | None
) -> None:
    from podcast_pipeline import drafter_runner
    from podcast_pipeline.dashboard_context import DashboardContext
    from podcast_pipeline.entrypoints.dashboard_jobs import run_summarize_job

    transcript = _write_transcript_file(tmp_path)
    workspace = tmp_path / "episode"
    workspace.mkdir()
    episode: dict[str, Any] = {"episode_id": "synthetic"}
    if hosts is not None:
        episode["hosts"] = hosts
    EpisodeWorkspaceStore(workspace).write_episode_yaml(episode)

    runner = _FakeRunner()
    monkeypatch.setattr(drafter_runner, "DrafterCliRunner", lambda **kwargs: runner)
    run_draft_pipeline(
        dry_run=False,
        workspace=workspace,
        episode_id="synthetic",
        transcript=transcript,
        chapters=None,
        candidates_per_asset=1,
        chunker_config=ChunkerConfig(),
        summarizer_config=StubSummarizerConfig(),
        timeout_seconds=None,
    )
    cli_prompts = [p for p in runner.prompts if "Asset type:" not in p]
    assert any("Transcript chunk:" in p for p in cli_prompts)
    assert any("Chunk summaries" in p for p in cli_prompts)
    if hosts is not None:
        assert all(", ".join(hosts) in p for p in cli_prompts)
    else:
        assert all("The podcast hosts are:" not in p for p in cli_prompts)

    runner.prompts.clear()
    ctx = DashboardContext(workspace=workspace)
    job = ctx.create_job("summarize")
    run_summarize_job(ctx, job)
    assert job.status == "completed", job.error
    assert runner.prompts == cli_prompts
    if hosts is None:
        ctx.layout.episode_yaml.unlink()
        runner.prompts.clear()
        job = ctx.create_job("summarize")
        run_summarize_job(ctx, job)
        assert job.status == "completed", job.error
        assert runner.prompts == cli_prompts


def test_draft_rejected_transcript_preserves_workspace_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import podcast_pipeline.drafter_runner as dr_mod

    runner = _FakeRunner()
    monkeypatch.setattr(dr_mod, "DrafterCliRunner", lambda **kwargs: runner)
    workspace = tmp_path / "workspace"
    source = _write_transcript_file(tmp_path)
    args = ["draft", "--workspace", str(workspace), "--transcript", str(source), "--candidates", "1"]

    def snapshot() -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in workspace.rglob("*") if p.is_file()}

    source.write_bytes(b"\xff")
    assert CliRunner().invoke(app, args).exit_code == 1
    assert not workspace.exists()
    source.write_bytes(b"First transcript.")
    assert CliRunner().invoke(app, args).exit_code == 0
    before = snapshot()
    calls = runner.call_count
    for invalid in (b"\xff", b"x" * (DEFAULT_LIMITS.source_bytes + 1)):
        source.write_bytes(invalid)
        result = CliRunner().invoke(app, [*args, "--host", "Someone"])
        assert result.exit_code == 1
        assert "UTF-8" in result.output
        assert snapshot() == before
        assert runner.call_count == calls

    source.write_bytes(b"Korrigiert.\r\n")
    assert CliRunner().invoke(app, args).exit_code == 0
    assert (workspace / "transcript/transcript.txt").read_bytes() == source.read_bytes()
    assert runner.call_count > calls


def test_ingest_publishes_admitted_bytes_if_source_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from podcast_pipeline.entrypoints import draft_pipeline

    store = _make_workspace(tmp_path / "workspace")
    source = _write_transcript_file(tmp_path)
    admitted = source.read_bytes()
    read_source = draft_pipeline.read_transcript_source

    def change_after_read(path: Path) -> str:
        text = read_source(path)
        path.write_bytes(b"\xff")
        return text

    monkeypatch.setattr(draft_pipeline, "read_transcript_source", change_after_read)
    _ingest_transcript(store=store, transcript=source)
    assert store.layout.transcript_path.read_bytes() == admitted
