import fcntl
import hashlib
import os
import threading
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from typer.testing import CliRunner

import podcast_pipeline.entrypoints.transcribe as module
from podcast_pipeline import asset_candidates_llm, episode_inputs, summary_inputs, workspace_store
from podcast_pipeline.asset_candidates_llm import generate_single_asset_candidates_llm
from podcast_pipeline.asset_refine_llm import RefineRequest, refine_asset_text
from podcast_pipeline.dashboard_context import DashboardContext
from podcast_pipeline.domain.intermediate_formats import EpisodeSummary
from podcast_pipeline.domain.models import TextFormat
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.entrypoints.draft_pipeline import run_llm_pipeline
from podcast_pipeline.episode_inputs import load_episode_context_from_workspace
from podcast_pipeline.pick_core import load_candidates
from podcast_pipeline.summary_artifacts import write_episode_summary_artifacts
from podcast_pipeline.summary_inputs import load_workspace_episode_summary
from podcast_pipeline.transcript_chunker import ChunkerConfig, write_transcript_chunks
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore, WorkspaceStoreError
from tests.test_draft_pipeline import _FakeRunner


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[EpisodeWorkspaceStore, list[str | None]]:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    output: list[str | None] = ["source A", "00:00:00 Old chapter"]

    def transcriber(*, args: list[str], **kwargs: Any) -> None:
        target = Path(args[args.index("--output-dir") + 1])
        (target / "transcript.txt").write_text(output[0] or "")
        if output[1] is not None:
            (target / "chapters.txt").write_text(output[1])

    monkeypatch.setattr(module, "_run_transcriber", transcriber)
    _run(store)
    return store, output


def _run(store: EpisodeWorkspaceStore, mode: module.TranscriptionMode = module.TranscriptionMode.draft) -> None:
    module.run_transcribe(
        workspace=store.layout.root, mode=mode, config=module.TranscribeConfig(command="synthetic-transcriber")
    )


def _cache(store: EpisodeWorkspaceStore) -> dict[Path, bytes]:
    write_transcript_chunks(
        layout=store.layout, transcript_path=store.layout.transcript_dir / "transcript.txt", config=ChunkerConfig()
    )
    write_episode_summary_artifacts(layout=store.layout, episode_summary=EpisodeSummary(summary_markdown="summary A"))
    return {
        p: p.read_bytes()
        for directory in [store.layout.transcript_chunks_dir, store.layout.summaries_dir]
        for p in directory.rglob("*")
        if p.is_file()
    }


@pytest.mark.parametrize(
    ("failure", "unchaptered"),
    [
        (name, absent)
        for name in ["transcript.txt", "chapters.txt", "episode.yaml", "provenance.json"]
        for absent in [False, True]
        if not (name == "chapters.txt" and absent)
    ],
)
def test_canonical_publication_failure_preserves_prior_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, unchaptered: bool
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    cached = _cache(store)
    paths = [
        store.layout.transcript_dir / "transcript.txt",
        store.layout.transcript_dir / "chapters.txt",
        store.layout.episode_yaml,
        store.layout.transcript_dir / "draft/provenance.json",
        store.layout.transcript_dir / "draft/transcript.txt",
        store.layout.transcript_dir / "draft/chapters.txt",
    ]
    before = {p: p.read_bytes() for p in paths}
    output[:] = ["source B", None if unchaptered else "00:00:00 New chapter"]
    replace = module.os.replace
    injected = []

    def fail(source: Path, target: Path) -> None:
        target = Path(target)
        wanted = next(p for p in paths if p.name == failure)
        if target == wanted and Path(source).suffix == ".tmp":
            injected.append(source)
            raise OSError("synthetic canonical replacement failure")
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "replace", fail)
        with pytest.raises(OSError):
            _run(store)
    assert injected
    assert {p: p.read_bytes() for p in paths} == before
    assert all(p.read_bytes() == data for p, data in cached.items())
    _run(store)
    assert paths[0].read_text() == "source B"


def test_transcription_rollback_keeps_backup_when_parent_sync_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    transcript = store.layout.transcript_dir / "transcript.txt"
    mode_transcript = store.layout.transcript_dir / "draft/transcript.txt"
    previous = transcript.read_bytes()
    output[0] = "source B"
    sync_dir = workspace_store._fsync_dir
    publication_failed = False

    def fail_provenance(**kwargs: Any) -> None:
        nonlocal publication_failed
        assert transcript.read_text() == "source B"
        publication_failed = True
        raise OSError("synthetic provenance failure")

    def fail_rollback_sync(path: Path, **kwargs: Any) -> None:
        if publication_failed and path == transcript.parent:
            raise OSError("synthetic rollback sync failure")
        sync_dir(path, **kwargs)

    monkeypatch.setattr(module, "_write_transcribe_provenance", fail_provenance)
    monkeypatch.setattr(workspace_store, "_fsync_dir", fail_rollback_sync)

    with pytest.raises(WorkspaceStoreError, match="synthetic rollback sync failure") as error:
        _run(store)

    (backup,) = (path for path in transcript.parent.glob(".backup-*") if path.read_bytes() == previous)
    assert str(backup) in str(error.value)
    assert backup.read_bytes() == transcript.read_bytes() == mode_transcript.read_bytes() == previous
    assert not list(mode_transcript.parent.glob(".backup-*"))
    assert not list(tmp_path.rglob(".restore-*"))


def test_transcribe_cli_reports_trigger_and_all_retained_backups_when_nested_rollback_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    transcript_dir = store.layout.transcript_dir
    mode_dir = transcript_dir / "draft"
    output[0] = "source B"
    sync_dir = workspace_store._fsync_dir
    publication_failed = False

    def fail_provenance(**kwargs: Any) -> None:
        nonlocal publication_failed
        publication_failed = True
        raise OSError("synthetic provenance failure")

    def fail_rollback_sync(path: Path, **kwargs: Any) -> None:
        if publication_failed and path in {transcript_dir, mode_dir}:
            raise OSError(f"synthetic rollback sync failure in {path.name}")
        sync_dir(path, **kwargs)

    monkeypatch.setattr(module, "_write_transcribe_provenance", fail_provenance)
    monkeypatch.setattr(workspace_store, "_fsync_dir", fail_rollback_sync)

    result = CliRunner().invoke(
        app, ["transcribe", "--workspace", str(store.layout.root), "--command", "synthetic-transcriber"]
    )

    assert result.exit_code == 1
    assert "synthetic provenance failure" in result.output
    backups = list(transcript_dir.rglob(".backup-*"))
    assert {path.parent for path in backups} == {transcript_dir, mode_dir}
    assert all(str(path) in result.output for path in backups)


def test_unchaptered_transcription_retires_only_current_mode_chapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    _run(store, module.TranscriptionMode.final)
    final_chapters = store.layout.transcript_dir / "final/chapters.txt"
    output[:] = ["new unchaptered source", None]
    _run(store)
    inputs = store.read_episode_yaml()["inputs"]
    assert "chapters" not in inputs and "chapters_draft" not in inputs
    assert inputs["chapters_final"] == "transcript/final/chapters.txt"
    assert final_chapters.read_text() == "00:00:00 Old chapter"
    assert not (store.layout.transcript_dir / "chapters.txt").exists()


@pytest.mark.parametrize("changed", [False, True])
def test_transcription_content_identity_controls_draft_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    import podcast_pipeline.drafter_runner as runner_module

    store, output = _setup(tmp_path, monkeypatch)
    cached = _cache(store)
    output[:] = ["source B" if changed else "source A", None]
    _run(store)
    fake = _FakeRunner()
    monkeypatch.setattr(runner_module, "DrafterCliRunner", lambda **kwargs: fake)
    run_llm_pipeline(store=store, candidates_per_asset=1, chunker_config=ChunkerConfig(), timeout_seconds=None)
    summary = store.layout.episode_summary_json_path().read_text()
    assert ("summary A" not in summary) if changed else ("summary A" in summary)
    prompts = "\n".join(fake.prompts)
    if changed:
        assert "source B" in prompts and "summary A" not in prompts and "source A" not in prompts
    else:
        assert all(p.read_bytes() == data for p, data in cached.items())
        assert not any("Transcript chunk:" in prompt for prompt in fake.prompts)


def test_manual_chapter_import_is_retired_with_new_unchaptered_transcript(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from podcast_pipeline.entrypoints.draft_pipeline import _publish_chapters

    store, output = _setup(tmp_path, monkeypatch)
    output[1] = None
    _run(store)
    assert "chapters_draft" not in store.read_episode_yaml()["inputs"]
    source = tmp_path / "manual-source.txt"
    source.write_text("00:00:01 Manual chapter")
    _publish_chapters(store, source.read_text())
    output[:] = ["new source", None]
    _run(store)
    assert source.read_text() == "00:00:01 Manual chapter"
    assert not (store.layout.transcript_dir / "chapters.txt").exists()
    assert "chapters" not in store.read_episode_yaml()["inputs"]
    assert "chapters_draft" not in store.read_episode_yaml()["inputs"]


def test_builtin_transcriber_does_not_republish_stale_mode_chapters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _output = _setup(tmp_path, monkeypatch)
    audio = tmp_path / "synthetic.wav"
    audio.write_bytes(b"invented audio bytes")
    with store.update_episode_yaml() as data:
        data["inputs"]["transcription_audio"] = audio.name

    def transcriber(*, env: dict[str, str], **kwargs: Any) -> None:
        # podcast-transcript >= 0.2.0 layout: <stem>-<12 hex of the absolute path>/<stem>.txt
        digest = hashlib.sha256(str(audio.resolve()).encode()).hexdigest()[:12]
        directory = Path(env["TRANSCRIPT_DIR"]) / f"{audio.stem}-{digest}"
        directory.mkdir(parents=True)
        (directory / f"{audio.stem}.txt").write_text("new built-in source")

    monkeypatch.setattr(module, "_run_transcriber", transcriber)
    module.run_transcribe(workspace=tmp_path, mode=module.TranscriptionMode.draft, config=module.TranscribeConfig())
    assert (store.layout.transcript_dir / "transcript.txt").read_text().strip() == "new built-in source"
    assert not (store.layout.transcript_dir / "chapters.txt").exists()
    assert not (store.layout.transcript_dir / "draft/chapters.txt").exists()
    assert "chapters" not in store.read_episode_yaml()["inputs"]


@pytest.mark.parametrize(
    ("use_mix", "missing"), [(False, False), (True, False), (False, True)], ids=["explicit", "mix-track", "missing"]
)
def test_changed_audio_refuses_publication_and_retry_uses_new_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_mix: bool, missing: bool
) -> None:
    store, _ = _setup(tmp_path, monkeypatch)
    for name in ("A.wav", "B.wav", "stem.wav"):
        (tmp_path / name).touch()

    def select(data: dict[str, Any], name: str) -> None:
        if use_mix:
            data["tracks"] = [
                {"track_id": "speaker", "path": "stem.wav"},
                {"track_id": "master", "role": "mix", "path": name},
            ]
        else:
            data["inputs"]["transcription_audio"] = name

    with store.update_episode_yaml() as data:
        select(data, "A.wav")
    root = store.layout.transcript_dir
    previous = {p: (p.stat().st_ino, p.read_bytes()) for p in root.rglob("*") if p.is_file()}
    attempts = []

    def transcriber(*, args: list[str], **kwargs: Any) -> None:
        source = Path(args[-1]).name
        attempts.append(source)
        target = Path(args[args.index("--output-dir") + 1])
        (target / "transcript.txt").write_text(source)
        with store.update_episode_yaml() as data:
            if source == "A.wav":
                select(data, "B.wav")
                if missing:
                    (tmp_path / "B.wav").unlink()
            else:
                data["title"] = "Edited during retry"

    monkeypatch.setattr(module, "_run_transcriber", transcriber)
    args = ["transcribe", "--workspace", str(tmp_path), "--command", "synthetic-transcriber", "--arg", "{audio_file}"]
    conflict = CliRunner().invoke(app, args)
    assert conflict.exit_code != 0
    message = "Cannot confirm the transcription audio source" if missing else "audio source changed"
    assert message in conflict.output
    assert {p: (p.stat().st_ino, p.read_bytes()) for p in previous} == previous
    if missing:
        (tmp_path / "B.wav").touch()
    retry = CliRunner().invoke(app, args)
    assert retry.exit_code == 0, retry.output
    assert attempts == ["A.wav", "B.wav"]
    assert (root / "transcript.txt").read_text() == "B.wav"
    assert store.read_episode_yaml()["title"] == "Edited during retry"


@pytest.mark.parametrize("change", ["unknown-user", "yaml-removed", "yaml-binary", "yaml-directory"])
def test_unconfirmable_selection_refuses_publication_with_a_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    store, _ = _setup(tmp_path, monkeypatch)
    (tmp_path / "A.wav").touch()
    with store.update_episode_yaml() as data:
        data["inputs"]["transcription_audio"] = "A.wav"
    root = store.layout.transcript_dir
    previous = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def transcriber(*, args: list[str], **kwargs: Any) -> None:
        target = Path(args[args.index("--output-dir") + 1])
        (target / "transcript.txt").write_text("Audio A")
        if change.startswith("yaml-"):
            store.layout.episode_yaml.unlink()
            if change == "yaml-binary":
                store.layout.episode_yaml.write_bytes(b"title: \xff\n")
            elif change == "yaml-directory":
                store.layout.episode_yaml.mkdir()
        else:
            with store.update_episode_yaml() as data:
                data["inputs"]["transcription_audio"] = "~synthetic-unknown-user-4711/mix.wav"

    monkeypatch.setattr(module, "_run_transcriber", transcriber)
    args = ["transcribe", "--workspace", str(tmp_path), "--command", "synthetic-transcriber", "--arg", "{audio_file}"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 2, result.output
    message = (
        "Cannot read episode.yaml" if change.startswith("yaml-") else "Cannot confirm the transcription audio source"
    )
    assert message in result.output
    assert {p: p.read_bytes() for p in previous} == previous


def _status(store: EpisodeWorkspaceStore) -> str:
    result = CliRunner().invoke(app, ["status", "--workspace", str(store.layout.root)])
    assert result.exit_code == 0, result.output
    return result.stdout


def _refine(store: EpisodeWorkspaceStore, fake: _FakeRunner) -> None:
    request = RefineRequest(asset_id="description", instruction="shorter", source_text="My own text")
    refine_asset_text(workspace=store.layout.root, request=request, runner=fake)


@pytest.mark.parametrize("interrupted", [False, True])
def test_texts_of_an_earlier_transcript_are_not_treated_as_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    import podcast_pipeline.drafter_runner as runner_module

    store, output = _setup(tmp_path, monkeypatch)
    fake = _FakeRunner()
    monkeypatch.setattr(runner_module, "DrafterCliRunner", lambda **kwargs: fake)
    _cache(store)
    draft = partial(
        run_llm_pipeline, store=store, candidates_per_asset=1, chunker_config=ChunkerConfig(), timeout_seconds=None
    )
    draft()
    assert "summaries/episode: ok" in _status(store)
    assert "summary A" in (load_episode_context_from_workspace(store.layout) or "")
    own_text = store.layout.selected_text_path("description", TextFormat.markdown)
    own_text.parent.mkdir(parents=True, exist_ok=True)
    own_text.write_text("My own text")

    output[:] = ["source B", None]
    _run(store, module.TranscriptionMode.final)
    if interrupted:
        # A draft that stopped early has already replaced the chunks, but not the summary.
        write_transcript_chunks(
            layout=store.layout, transcript_path=store.layout.transcript_path, config=ChunkerConfig()
        )

    status = _status(store)
    assert "summaries/episode: outdated" in status
    assert "copy/candidates: ok (from an earlier transcript)" in status
    steps = status.split("Next steps:\n")[1].splitlines()
    assert steps[0].startswith(f"Run `podcast draft --workspace {tmp_path}")
    assert "podcast pick" in steps[0]
    assert not any("podcast review" in step or step.startswith("Run `podcast pick") for step in steps)
    assert DashboardContext(workspace=tmp_path).get_status_json()["stages"]["summary_outdated"]

    context = load_episode_context_from_workspace(store.layout)
    assert context is not None and "source B" in context and "summary A" not in context
    fake.prompts.clear()
    with pytest.raises(RuntimeError, match="earlier transcript.*podcast draft"):
        generate_single_asset_candidates_llm(workspace=tmp_path, asset_id="description")
    assert fake.prompts == []
    result = CliRunner().invoke(app, ["draft-candidates", "--workspace", str(tmp_path)])
    assert result.exit_code == 2 and "earlier transcript" in result.output

    # The next draft renews everything and leaves the producer's text alone.
    draft()
    status = _status(store)
    assert "summaries/episode: ok" in status and "earlier transcript" not in status
    assert own_text.read_text() == "My own text"
    assert generate_single_asset_candidates_llm(workspace=tmp_path, asset_id="description", candidates_per_asset=1)


def test_review_reports_an_omitted_summary_without_holding_the_workspace_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    _cache(store)
    output[:] = ["source B", None]
    _run(store)
    reported = []

    def echo(message: str, **kwargs: Any) -> None:
        # The dashboard's progress output waits for requests that wait for this lock.
        fd = os.open(tmp_path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        reported.append(message)

    monkeypatch.setattr(episode_inputs.typer, "echo", echo)
    assert "source B" in (load_episode_context_from_workspace(store.layout) or "")
    assert len(reported) == 1 and "earlier transcript" in reported[0]


class _FailingRunner(_FakeRunner):
    """Fails at the last text, like an agent that stops during a draft."""

    def run(self, prompt_text: str) -> dict[str, Any]:
        if "youtube_description" in prompt_text:
            raise RuntimeError("synthetic failure")
        return super().run(prompt_text)


def _pick(store: EpisodeWorkspaceStore, answer: str) -> Result:
    args = ["pick", "--workspace", str(store.layout.root), "--asset-id", "description"]
    return CliRunner().invoke(app, args, input=answer)


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded origin", "candidates of an old version"])
def test_texts_of_an_earlier_transcript_are_not_preselected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool
) -> None:
    import podcast_pipeline.drafter_runner as runner_module

    store, output = _setup(tmp_path, monkeypatch)
    fake = _FakeRunner()
    monkeypatch.setattr(runner_module, "DrafterCliRunner", lambda **kwargs: fake)
    draft = partial(
        run_llm_pipeline, store=store, candidates_per_asset=1, chunker_config=ChunkerConfig(), timeout_seconds=None
    )
    draft()
    (old,) = load_candidates(layout=store.layout, asset_id="description")["description"]
    if not recorded:
        for candidates in load_candidates(layout=store.layout, asset_id=None).values():
            for candidate in candidates:
                candidate.provenance[0].metadata.clear()
                store.write_candidate(candidate)

    output[:] = ["source B", None]
    _run(store)
    fake = _FailingRunner()
    with pytest.raises(RuntimeError, match="synthetic failure"):
        draft()

    # The summary is new, all candidates are old.
    stages = DashboardContext(workspace=tmp_path).get_status_json()["stages"]
    assert not stages["summary_outdated"]
    assert stages["candidates_outdated"] is recorded and stages["draft_unfinished"]
    if recorded:
        result = _pick(store, "\n")
        assert result.exit_code == 1 and "All candidates are from an earlier transcript" in result.output
        assert not store.layout.copy_selected_dir.exists()

    fake = _FakeRunner()
    draft(resume=True)
    new = load_candidates(layout=store.layout, asset_id="description")["description"][1]
    dashboard = DashboardContext(workspace=tmp_path)
    stages = dashboard.get_status_json()["stages"]
    assert not stages["candidates_outdated"] and not stages["draft_unfinished"]
    (asset,) = (asset for asset in dashboard.get_assets_json() if asset["asset_id"] == "description")
    origin = [candidate["current_transcript"] for candidate in asset["candidates"]]
    assert origin == [False if recorded else None, True]

    result = _pick(store, "\n")
    assert result.exit_code == 0, result.output
    assert (f"{old.candidate_id} (earlier transcript)" in result.output) is recorded
    assert f"candidate={new.candidate_id}" in result.output
    # The producer can still choose the old text, and then it stays the default.
    assert f"candidate={old.candidate_id}" in _pick(store, "1\n").output
    assert f"candidate={old.candidate_id}" in _pick(store, "\n").output


@pytest.mark.parametrize("reader", ["candidates", "review"])
def test_prompt_context_does_not_mix_two_transcripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    _cache(store)
    output[:] = ["source B", "00:00:00 New chapter"]
    module_, name = {
        "candidates": (summary_inputs, "_read_summary"),
        "review": (episode_inputs, "_read_episode_metadata"),
    }[reader]
    read = getattr(module_, name)
    publications: list[threading.Thread] = []

    def publish_meanwhile(*args: Any) -> Any:
        result = read(*args)
        publications.append(threading.Thread(target=_run, args=(store,)))
        publications[0].start()
        publications[0].join(0.3)  # It has to wait until the rest of the context is read.
        return result

    monkeypatch.setattr(module_, name, publish_meanwhile)
    if reader == "candidates":
        context = str(asset_candidates_llm._load_workspace_context(tmp_path))
    else:
        context = load_episode_context_from_workspace(store.layout) or ""
        assert "source A" in context
    publications[0].join()

    assert "summary A" in context and "Old chapter" in context
    assert store.layout.transcript_path.read_text() == "source B"


def test_refining_leaves_out_the_summary_of_an_earlier_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    _cache(store)
    fake = _FakeRunner()
    _refine(store, fake)
    assert "summary A" in fake.prompts[-1]
    output[:] = ["source B", None]
    _run(store)
    _refine(store, fake)
    assert "My own text" in fake.prompts[-1] and "summary A" not in fake.prompts[-1]
    assert "earlier transcript" in capsys.readouterr().err


@pytest.mark.parametrize("missing", ["manifest", "transcript", "digest"])
def test_a_summary_of_unknown_origin_stays_usable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    store, output = _setup(tmp_path, monkeypatch)
    _cache(store)
    output[:] = ["source B", None]
    if missing == "digest":
        # Summaries written without chunks record no chunk digest.
        (store.layout.transcript_chunks_dir / "complete.json").unlink()
        write_episode_summary_artifacts(
            layout=store.layout, episode_summary=EpisodeSummary(summary_markdown="summary A")
        )
        _run(store)
        write_transcript_chunks(
            layout=store.layout, transcript_path=store.layout.transcript_path, config=ChunkerConfig()
        )
    else:
        _run(store)
        path = store.layout.transcript_path
        (path if missing == "transcript" else store.layout.transcript_chunks_dir / "complete.json").unlink()
    assert load_workspace_episode_summary(store.layout).summary_markdown == "summary A"
