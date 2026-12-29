from __future__ import annotations

import shlex
from pathlib import Path

import pytest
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


def _next_steps(workspace: Path) -> list[str]:
    result = CliRunner().invoke(app, ["status", "--workspace", str(workspace)])
    assert result.exit_code == 0, result.output
    return result.stdout.split("Next steps:\n")[1].splitlines()


def test_status_next_steps_follow_the_workflow(tmp_path: Path) -> None:
    workspace = tmp_path / "episode"
    runner = CliRunner()
    assert runner.invoke(app, ["init", "--episode-id", "ep_1", "--workspace", str(workspace)]).exit_code == 0
    steps = _next_steps(workspace)
    assert [step.split(" --workspace")[0] for step in steps[:2]] == ["Run `podcast transcribe", "Run `podcast draft"]
    assert steps[1].endswith("to generate copy candidates.")
    assert not any("podcast review" in step for step in steps)

    transcript = tmp_path / "transcript.txt"
    transcript.write_text("Ada: Willkommen zur Folge.")
    drafted = tmp_path / "drafted"
    args = ["draft", "--dry-run", "--workspace", str(drafted), "--transcript", str(transcript), "--candidates", "1"]
    assert runner.invoke(app, args).exit_code == 0
    steps = _next_steps(drafted)
    assert steps[0].startswith(f"Optionally run `podcast review --workspace {drafted} --asset-id <asset>`")
    assert steps[1].startswith("Run `podcast pick")

    # A single candidate per text is selected without asking; a review is no next step any more.
    assert runner.invoke(app, ["pick", "--workspace", str(drafted)]).exit_code == 0
    steps = _next_steps(drafted)
    assert steps[0].startswith("After selecting copy, run `podcast produce")
    assert not any("podcast review" in step for step in steps)


def test_status_shows_missing_cli_hints_on_separate_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("agents: {drafter: {command: no-such-drafter-cli}}")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config))
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    lines = result.output.splitlines()
    start = lines.index("Missing drafter CLI: `no-such-drafter-cli`.")
    assert lines[start + 2].startswith("Install: ")
    assert "\\n" not in result.output


def test_status_shows_recorded_production_and_cms_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(tmp_path / "no-global-config.yaml"))
    (tmp_path / "episode.yaml").write_text("episode_id: ep\ncms:\n  base_url: https://example.org\n")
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
        '"outputs_downloaded_at":"2026-12-10T00:00:00Z","output_receipt":{"auphonic/outputs/ep.mp3":3},'
        '"output_sha256":{"auphonic/outputs/ep.mp3":"' + "a" * 64 + '"}}]}'
    )
    cms.write_text('{"base_url":"https://example.org","episode_id":42}')
    result = runner.invoke(app, args)
    assert result.exit_code == 0
    assert "uuid=new, last_known_state=done, outputs_downloaded_at=2026-12-10T00:00:00" in result.output
    assert "podcast produce --workspace" not in result.output
    assert "podcast cms-publish --workspace" in result.output


def test_status_suggests_refresh_for_size_only_receipt(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text(
        '{"episode_id":"ep","root_dir":".","auphonic_production_uuid":"new",'
        '"auphonic_productions":[{"uuid":"new","last_known_state":"done",'
        '"outputs_downloaded_at":"2026-12-10T00:00:00Z","output_receipt":{"auphonic/outputs/ep.mp3":3}}]}'
    )
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "incomplete SHA-256 receipt" in result.output
    assert result.output.index("podcast produce --workspace") < result.output.index("podcast cms-draft --workspace")


def test_status_asks_for_the_transcript_even_when_chunks_exist(tmp_path: Path) -> None:
    chunks = tmp_path / "transcript/chunks"
    chunks.mkdir(parents=True)
    (chunks / "chunk_0001.txt").write_text("text")
    (chunks / "chunk_0001.json").write_text("{}")
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"podcast transcribe --workspace {tmp_path}" in result.output


def test_status_missing_production_needs_a_deliberate_restart(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text(
        '{"episode_id":"ep","root_dir":".","auphonic_production_uuid":"gone",'
        '"auphonic_productions":[{"uuid":"gone","last_known_state":"missing"}]}'
    )
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "uuid=gone, last_known_state=missing" in result.output
    assert f"podcast produce --restart --workspace {tmp_path}" in result.output
    assert f"run `podcast produce --workspace {tmp_path}`" not in result.output


@pytest.mark.parametrize(
    "cms_config,line,step",
    [
        (None, ", configured site: no", "podcast cms-draft --workspace"),
        ("base_url: https://production.example", ", configured site: no", "podcast cms-draft --workspace"),
        ("base_url: https://example.org\n  parent_id: 7", ", configured podcast: no", "move cms/draft.json to a"),
        ("base_url: https://example.org\n  parent_title: Other", ", configured podcast: unverified", "it confirms"),
        ("base_url: https://example.org\n  parent_id: 8", "", "cms-publish --workspace"),
    ],
)
def test_status_publish_hint_needs_the_configured_cms_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cms_config: str | None, line: str, step: str
) -> None:
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(tmp_path / "no-global-config.yaml"))
    if cms_config is not None:
        (tmp_path / "episode.yaml").write_text(f"episode_id: ep\ncms:\n  {cms_config}\n")
    cms = tmp_path / "cms/draft.json"
    cms.parent.mkdir()
    cms.write_text('{"base_url":"https://example.org","parent_id":8,"episode_id":42}')
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"episode_id=42, audio_attached=true, transcript_pending=false{line}\n" in result.output
    assert step in result.output.replace("\n", " ")
    assert ("cms-publish" in result.output) == (step in {"it confirms", "cms-publish --workspace"})


def test_status_oversized_cms_checkpoint_does_not_exhaust_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from podcast_pipeline.entrypoints import status

    cms = tmp_path / "cms/draft.json"
    cms.parent.mkdir()
    cms.write_bytes(b" " * (64 * 1024 + 1))
    monkeypatch.setattr(status, "MAX_STATUS_TOTAL_BYTES", 64 * 1024 - 1)
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "Checklist:" in result.output
    assert "cms/draft.json: invalid" in result.output


def test_status_reads_episode_yaml_within_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from podcast_pipeline.entrypoints import status

    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(tmp_path / "no-global-config.yaml"))
    (tmp_path / "episode.yaml").write_text("episode_id: ep\ncms:\n  base_url: https://example.org\n")
    cms = tmp_path / "cms/draft.json"
    cms.parent.mkdir()
    cms.write_text('{"base_url":"https://example.org","episode_id":42}')
    monkeypatch.setattr(status, "MAX_STATUS_TOTAL_BYTES", cms.stat().st_size)
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "inspection incomplete" in result.output
    assert "cms-publish" not in result.output


def test_status_parent_mismatch_without_stored_ids_keeps_the_draft_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(tmp_path / "no-global-config.yaml"))
    (tmp_path / "episode.yaml").write_text("episode_id: ep\ncms:\n  base_url: https://example.org\n  parent_id: 7\n")
    cms = tmp_path / "cms/draft.json"
    cms.parent.mkdir()
    cms.write_text('{"base_url":"https://example.org","parent_id":8}')
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert "configured podcast: no" not in result.output
    assert f"podcast cms-draft --workspace {tmp_path}` after preparing" in result.output


def test_status_matches_chunks_by_workspace_id(tmp_path: Path) -> None:
    chunks = tmp_path / "transcript/chunks"
    summaries = tmp_path / "summaries/chunks"
    chunks.mkdir(parents=True)
    summaries.mkdir(parents=True)
    for name in ("chunk_0001.txt", "chunk_0002.txt", "chunk_0001.json", "chunk_0003.json", "chunk_2.json"):
        (chunks / name).touch()
    for chunk_id in (2, 4):
        (summaries / f"chunk_{chunk_id:04d}.summary.json").touch()

    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "Missing chunk metadata: chunk_0002\n" in result.output
    assert "Missing chunk text: chunk_0003\n" in result.output
    assert "Orphan chunk summaries: chunk_0002, chunk_0004\n" in result.output
    assert "Ready for summary: chunk_0001\n" in result.output


def test_status_shows_pairs_awaiting_summary(tmp_path: Path) -> None:
    chunks = tmp_path / "transcript/chunks"
    chunks.mkdir(parents=True)
    for suffix in ("txt", "json"):
        (chunks / f"chunk_10000.{suffix}").touch()
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "Ready for summary: chunk_10000\n" in result.output
    assert "summaries/chunks/*.summary.json: 0 file(s)" in result.output
    assert "Missing chunk" not in result.output
    assert "Orphan chunk" not in result.output


def test_status_lists_every_chunk_id_as_wrapped_ranges(tmp_path: Path) -> None:
    chunks = tmp_path / "transcript/chunks"
    chunks.mkdir(parents=True)
    texts = [*range(1, 101), *range(200, 260, 2), 10**18, 10**18 + 1]
    for chunk_id in texts:
        (chunks / f"chunk_{chunk_id:04d}.txt").touch()
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    lines = result.output.split("  - Missing chunk metadata: ")[1].splitlines()
    listed = [lines[0], *[line for line in lines[1:] if line.startswith("    chunk_")]]
    assert len(listed) > 1
    assert all(len(line) <= 200 for line in listed)
    expected = [
        "chunk_0001-chunk_0100",
        *(f"chunk_{chunk_id:04d}" for chunk_id in range(200, 260, 2)),
        f"chunk_{10**18}-chunk_{10**18 + 1}",
    ]
    assert " ".join(line.strip() for line in listed).split(", ") == expected


def test_status_verifies_episode_summary_and_guides_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from podcast_pipeline.domain.intermediate_formats import EpisodeSummary
    from podcast_pipeline.entrypoints import status
    from podcast_pipeline.summary_artifacts import write_episode_summary_artifacts
    from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout

    layout = EpisodeWorkspaceLayout(root=tmp_path)
    runner = CliRunner()
    args = ["status", "--workspace", str(tmp_path)]
    hint = f"Run `podcast draft --workspace {shlex.quote(str(tmp_path))}` to regenerate the episode summary."
    assert "summaries/episode: missing" in runner.invoke(app, args).output

    layout.transcript_chunks_dir.mkdir(parents=True)
    chunks = layout.transcript_chunks_dir / "complete.json"
    chunks.write_text('{"generation": 1}')
    summary = EpisodeSummary(summary_markdown="Episode notes")
    write_episode_summary_artifacts(layout=layout, episode_summary=summary)
    marker = layout.episode_summary_dir / "complete.json"
    for artifact in (marker, layout.episode_summary_html_path(), chunks):
        if artifact == marker:
            marker.unlink()
        else:
            artifact.write_text("changed")
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert "summaries/episode: inconsistent" in result.output
        assert hint in result.output
        if artifact == marker:
            assert not marker.exists()
        else:
            assert artifact.read_text() == "changed"
        write_episode_summary_artifacts(layout=layout, episode_summary=summary)
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        assert "summaries/episode: ok" in result.output
        assert hint not in result.output

    total = chunks.stat().st_size + sum(path.stat().st_size for path in layout.episode_summary_dir.iterdir())
    monkeypatch.setattr(status, "MAX_STATUS_TOTAL_BYTES", total - 1)
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "Status inspection incomplete" in result.output
    assert "Checklist:" not in result.output


def test_status_refuses_redirected_summary_directory(tmp_path: Path) -> None:
    from podcast_pipeline.domain.intermediate_formats import EpisodeSummary
    from podcast_pipeline.summary_artifacts import write_episode_summary_artifacts
    from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout

    workspace = tmp_path / "episode"
    outside = EpisodeWorkspaceLayout(root=tmp_path / "outside")
    outside.transcript_chunks_dir.mkdir(parents=True)
    (outside.transcript_chunks_dir / "complete.json").write_text('{"generation": 1}')
    write_episode_summary_artifacts(layout=outside, episode_summary=EpisodeSummary(summary_markdown="Notes"))
    layout = EpisodeWorkspaceLayout(root=workspace)
    layout.transcript_chunks_dir.mkdir(parents=True)
    (layout.transcript_chunks_dir / "complete.json").write_text('{"generation": 1}')
    layout.episode_summary_dir.parent.mkdir(parents=True)
    layout.episode_summary_dir.symlink_to(outside.episode_summary_dir, target_is_directory=True)

    result = CliRunner().invoke(app, ["status", "--workspace", str(workspace)])
    assert result.exit_code == 0, result.output
    assert "summaries/episode: inconsistent (summaries/episode is not a regular workspace directory)" in result.output
    assert "Replace `summaries/episode` with regular directories inside the workspace" in result.output
    assert "podcast draft" not in result.output


@pytest.mark.parametrize("redirected", [("summaries",), ("transcript",), ("summaries", "transcript")])
def test_status_names_redirected_parents_before_probing_children(tmp_path: Path, redirected: tuple[str, ...]) -> None:
    workspace = tmp_path / "episode"
    workspace.mkdir()
    for name in redirected:
        (tmp_path / f"outside-{name}").mkdir()
        (workspace / name).symlink_to(tmp_path / f"outside-{name}", target_is_directory=True)

    result = CliRunner().invoke(app, ["status", "--workspace", str(workspace)])
    assert result.exit_code == 0, result.output
    labels = ", ".join(f"`{name}`" for name in sorted(redirected))
    assert f"Replace {labels} with regular directories inside the workspace" in result.output
    assert f"podcast status --workspace {shlex.quote(str(workspace))}` again." in result.output
    assert "podcast draft" not in result.output
    assert "podcast transcribe" not in result.output
    if "transcript" in redirected:
        expected = "transcript/transcript.txt: inconsistent (transcript is not a regular workspace directory)"
        assert expected in result.output
    first = "summaries" if "summaries" in redirected else "transcript"
    assert f"summaries/episode: inconsistent ({first} is not a regular workspace directory)" in result.output
    assert not any(list((tmp_path / f"outside-{name}").iterdir()) for name in redirected)


def test_status_refuses_redirected_chunk_summary_directory(tmp_path: Path) -> None:
    workspace = tmp_path / "episode"
    (workspace / "summaries").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (workspace / "summaries" / "chunks").symlink_to(tmp_path / "outside", target_is_directory=True)

    result = CliRunner().invoke(app, ["status", "--workspace", str(workspace)])
    assert result.exit_code == 0, result.output
    assert "Replace `summaries/chunks` with regular directories inside the workspace" in result.output
    assert "podcast draft" not in result.output


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"episode_id: one\nepisode_id: two\n", "Duplicate YAML key at {path}, line 2, column 1"),
        (b"episode_id: [\n", "Invalid YAML at {path}: "),
        (b"- a\n", "Expected mapping YAML at {path}, got list"),
        (b"", "episode_id"),
        (b"episode_id: 3\n", "episode_id"),
        (b"episode_id: \xff\n", "utf-8"),
        (b"episode_id: ep\nrecorded: 2026-99-99\n", "Invalid YAML at {path}: month must be in 1..12"),
    ],
)
def test_status_reports_a_broken_episode_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes, reason: str
) -> None:
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(tmp_path / "no-global-config.yaml"))
    path = tmp_path / "episode.yaml"
    path.write_bytes(content)
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "  - episode.yaml: invalid\n" in result.output
    (step,) = [line for line in result.output.splitlines() if line.startswith("Fix episode.yaml")]
    assert reason.format(path=path) in step

    path.write_text("episode_id: ep\n")
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert "  - episode.yaml: ok\n" in result.output
    assert "Fix episode.yaml" not in result.output
    path.unlink()
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert "  - episode.yaml: missing\n" in result.output
    assert "Fix episode.yaml" not in result.output


def test_status_reports_a_dangling_episode_yaml_symlink(tmp_path: Path) -> None:
    (tmp_path / "episode.yaml").symlink_to(tmp_path / "gone.yaml")
    result = CliRunner().invoke(app, ["status", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "  - episode.yaml: invalid\n" in result.output
