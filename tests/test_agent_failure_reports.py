"""``podcast draft``, ``podcast review`` and the dashboard name an agent failure in readable words."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from uuid import UUID

import pytest
import yaml
from typer.testing import CliRunner, Result

from podcast_pipeline.dashboard_context import DashboardContext
from podcast_pipeline.domain.models import Candidate
from podcast_pipeline.entrypoints import dashboard_jobs
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore

_CREATOR_OK = {"applied": True, "done": True, "candidate": {"content": "Synthetic copy"}}


def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **scripts: str) -> Path:
    config = tmp_path / "config.yaml"
    agents = {role: {"command": sys.executable, "args": ["-c", script]} for role, script in scripts.items()}
    config.write_text(yaml.safe_dump({"agents": agents}), encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config))
    monkeypatch.delenv("PODCAST_PIPELINE_AGENT_TIMEOUT", raising=False)
    store = EpisodeWorkspaceStore(tmp_path / "episode")
    store.write_episode_yaml({"episode_id": "episode"})
    store.layout.transcript_dir.mkdir(parents=True)
    (store.layout.transcript_dir / "transcript.txt").write_text("Synthetic transcript\n", encoding="utf-8")
    return store.layout.root


def _answers(payload: object) -> str:
    return f"import sys; sys.stdin.read(); print({json.dumps(payload)!r})"


def _assert_reported(result: Result, message: str) -> None:
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert message in result.output
    assert "PRIVATE" not in result.output


@pytest.mark.parametrize(
    ("creator", "reviewer", "message"),
    [
        ("raise SystemExit(7)", "pass", "Review stopped: Creator CLI failed with exit code 7"),
        (
            _answers({"applied": True, "done": True, "candidate": {"content": ["PRIVATE"]}}),
            "pass",
            "Review stopped: The agent's answer does not match the expected format (content: ",
        ),
        (
            _answers(_CREATOR_OK),
            _answers({"verdict": "PRIVATE"}),
            "Review stopped: The agent's answer does not match the expected format (verdict: ",
        ),
        (
            _answers(_CREATOR_OK),
            _answers({"verdict": "ok", "PRIVATE": 1}),
            "Review stopped: The agent's answer does not match the expected format (unexpected field: ",
        ),
    ],
    ids=["exit-code", "creator-answer", "reviewer-answer", "unexpected-field"],
)
def test_review_reports_agent_failure(
    creator: str, reviewer: str, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch, creator=creator, reviewer=reviewer)
    _assert_reported(CliRunner().invoke(app, ["review", "--workspace", str(root)]), message)
    assert not (root / "copy/selected").exists()


@pytest.mark.parametrize("saved_before", [False, True], ids=["same-run", "saved-candidate"])
def test_review_reports_a_reused_candidate_id(
    saved_before: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        "import json, sys; asked = sys.stdin.read(); "
        "print(json.dumps({'applied': True, 'done': False, 'candidate': {"
        "'candidate_id': '00000000-0000-0000-0000-000000000001', 'created_at': '2026-01-01T00:00:00Z', "
        "'content': f'Synthetic copy {len(asked)}'}}))"
    )
    root = _workspace(tmp_path, monkeypatch, creator=script, reviewer=_answers({"verdict": "changes_requested"}))
    if saved_before:
        EpisodeWorkspaceStore(root).write_candidate(
            Candidate(candidate_id=UUID(int=1), asset_id="description", content="Earlier copy")
        )
    _assert_reported(
        CliRunner().invoke(app, ["review", "--workspace", str(root)]),
        "Review stopped: Review candidate identity cannot change",
    )


def test_review_reports_invalid_timeout_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _workspace(tmp_path, monkeypatch, creator="pass", reviewer="pass")
    monkeypatch.setenv("PODCAST_PIPELINE_AGENT_TIMEOUT", "soon")
    _assert_reported(
        CliRunner().invoke(app, ["review", "--workspace", str(root)]),
        "Review stopped: PODCAST_PIPELINE_AGENT_TIMEOUT must be a finite positive number",
    )


@pytest.mark.parametrize(
    ("script", "message"),
    [
        (_answers({"bullets": ["PRIVATE"]}), "Error: The agent's answer does not match the expected format (summary_"),
        (
            _answers({"chunk_id": 2, "summary_markdown": "Synthetic"}),
            "Error: Chunk summary identity does not match requested chunk 1",
        ),
        (
            "import sys; asked = sys.stdin.read(); "
            "print('{\"summary_markdown\": \"%s\"}' % ('x' * (1 if 'transcript chunk' in asked else 1024 * 1024)))",
            "Error: episode_summary.json exceeds the 1048576-byte summary artifact limit",
        ),
        (
            "import sys; asked = sys.stdin.read(); "
            "print('{\"candidates\": []}' if 'Asset type' in asked else '{\"summary_markdown\": \"Synthetic\"}')",
            "Error: Drafter returned 0 candidates for description, expected 1",
        ),
    ],
    ids=["summary-answer", "chunk-id", "oversized-summary", "candidate-count"],
)
def test_draft_reports_unusable_answer(
    script: str, message: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, monkeypatch, drafter=script)
    _assert_reported(CliRunner().invoke(app, ["draft", "--workspace", str(root), "--candidates", "1"]), message)


def test_dashboard_jobs_report_unusable_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _workspace(
        tmp_path,
        monkeypatch,
        drafter=_answers({"bullets": ["PRIVATE"]}),
        creator=_answers(_CREATOR_OK),
        reviewer=_answers({"verdict": "PRIVATE"}),
    )
    ctx = DashboardContext(workspace=root)
    draft, summarize, review = (ctx.create_job(stage) for stage in ("draft", "summarize", "review"))

    dashboard_jobs.run_draft_job(ctx, draft, 1, None)
    dashboard_jobs.run_summarize_job(ctx, summarize)  # The failed draft left the chunks.
    dashboard_jobs.run_review_job(ctx, review, "description", 1)

    for job in (draft, summarize, review):
        assert job.status == "failed"
        assert job.error is not None
        assert job.error.startswith("The agent's answer does not match the expected format ("), job.stage
        assert "PRIVATE" not in job.error
