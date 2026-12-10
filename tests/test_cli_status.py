from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from podcast_pipeline.entrypoints.cli import app


def test_cli_status_reports_latest_review(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = tmp_path / "workspace"

    result = runner.invoke(
        app,
        [
            "review",
            "--fake-runner",
            "--workspace",
            str(workspace),
        ],
    )
    assert result.exit_code == 0, result.stdout

    result = runner.invoke(
        app,
        [
            "status",
            "--workspace",
            str(workspace),
        ],
    )

    assert result.exit_code == 0, result.stdout
    assert "Asset: description" in result.stdout
    assert "Iteration: 2/3" in result.stdout
    assert "Verdict: ok" in result.stdout
    assert "Outcome: converged" in result.stdout
    assert "Blocking issues: none" in result.stdout


def test_status_guides_real_copy_workflow(tmp_path: Path) -> None:
    runner = CliRunner()
    summary = tmp_path / "summaries/episode/episode_summary.json"
    summary.parent.mkdir(parents=True)
    summary.write_text("{}")
    result = runner.invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"podcast transcribe --workspace {tmp_path}" in result.output
    assert f"podcast draft --workspace {tmp_path}" in result.output
    assert "draft-candidates" not in result.output
    candidate = tmp_path / "copy/candidates/description/candidate_1.json"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("{}")
    result = runner.invoke(app, ["status", "--workspace", str(tmp_path)])
    assert f"podcast pick --workspace {tmp_path}" in result.output
    assert "stub" in runner.invoke(app, ["draft-candidates", "--help"]).output.lower()


def test_status_shows_recorded_production_and_cms_steps(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    state.write_text('{"episode_id":"ep","root_dir":".","auphonic_production_uuid":"old"}')
    cms = tmp_path / "cms/draft.json"
    cms.parent.mkdir()
    args = ["status", "--workspace", str(tmp_path)]
    runner = CliRunner()
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    assert "uuid=old, last_known_state=unknown, outputs_downloaded_at=unknown" in result.output
    assert "podcast produce --workspace" in result.output
    cms.write_text('{"base_url":"https://example.org","episode_id":42,"transcript_pending":true}')
    result = runner.invoke(app, args)
    assert "episode_id=42, audio_attached=true, transcript_pending=true" in result.output
    assert "podcast cms-draft --workspace" in result.output
    assert "cms-publish" not in result.output
    state.write_text(
        '{"episode_id":"ep","root_dir":".","auphonic_production_uuid":"new",'
        '"auphonic_productions":[{"uuid":"new","last_known_state":"done",'
        '"outputs_downloaded_at":"2026-12-10T00:00:00Z"}]}'
    )
    cms.write_text('{"base_url":"https://example.org","episode_id":42}')
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    assert "uuid=new, last_known_state=done, outputs_downloaded_at=2026-12-10T00:00:00" in result.output
    assert "podcast produce --workspace" not in result.output
    assert "podcast cms-publish --workspace" in result.output
