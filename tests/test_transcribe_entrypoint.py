from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest
import typer
from typer.testing import CliRunner

import podcast_pipeline.entrypoints.transcribe as transcribe
from podcast_pipeline.agent_runners import AgentRunnerError
from podcast_pipeline.entrypoints.cli import app
from podcast_pipeline.entrypoints.transcribe import (
    _args_need_audio_file,
    _default_args_for_command,
    _podcast_transcript_plaintext_path,
    _podcast_transcript_prefix,
    _render_args,
    _resolve_audio_file,
    _update_episode_inputs,
    _validate_command,
    _write_transcribe_provenance,
)
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore
from tests.session_support import HANG_GUARD_SECONDS


def test_cli_transcribe_rejects_invalid_mode(tmp_path: Path) -> None:
    runner = CliRunner()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = runner.invoke(
        app,
        [
            "transcribe",
            "--workspace",
            str(workspace),
            "--mode",
            "invalid",
        ],
    )

    assert result.exit_code != 0
    output = result.stdout + result.stderr
    assert "mode must be 'draft' or 'final'" in output


@pytest.mark.parametrize("command", ["", " ", "podcast transcript"])
def test_validate_command_rejects_invalid_inputs(command: str) -> None:
    with pytest.raises(typer.BadParameter):
        _validate_command(command)


def test_validate_command_accepts_single_token_command() -> None:
    assert _validate_command("transcribe") == "transcribe"


def test_cli_transcribe_says_how_to_get_a_missing_transcriber(tmp_path: Path) -> None:
    (tmp_path / "episode.yaml").write_text("episode_id: ep_1\ninputs: {transcription_audio: mix.mp3}\n")
    (tmp_path / "mix.mp3").write_bytes(b"audio")
    args = ["transcribe", "--workspace", str(tmp_path), "--command", "no-such-transcriber"]
    result = CliRunner().invoke(app, args, env={"COLUMNS": "400"})
    assert result.exit_code == 2
    assert "Transcribe command not found: no-such-transcriber." in result.output
    assert "https://github.com/ephes/podcast-transcript" in result.output


def test_render_args_rejects_unknown_placeholder() -> None:
    with pytest.raises(typer.BadParameter):
        _render_args(
            ("run", "{unknown}"),
            mode="draft",
            output_dir=Path("/tmp/out"),
            workspace=Path("/tmp"),
            audio_file=Path("/tmp/audio.mp3"),
        )


def test_render_args_renders_known_placeholders(tmp_path: Path) -> None:
    output_dir = tmp_path / "output"
    workspace = tmp_path / "workspace"
    audio_file = tmp_path / "audio.mp3"
    args = ("--mode", "{mode}", "--output-dir", "{output_dir}", "--workspace", "{workspace}", "{audio_file}")
    rendered = _render_args(
        args,
        mode="final",
        output_dir=output_dir,
        workspace=workspace,
        audio_file=audio_file,
    )
    assert rendered == [
        "--mode",
        "final",
        "--output-dir",
        str(output_dir),
        "--workspace",
        str(workspace),
        str(audio_file),
    ]


def test_default_args_use_audio_file_for_transcribe_command() -> None:
    assert _default_args_for_command("transcribe") == ("{audio_file}",)


def test_default_args_keep_legacy_contract_for_other_commands() -> None:
    assert _default_args_for_command("custom-transcriber") == ("--mode", "{mode}", "--output-dir", "{output_dir}")


def test_args_need_audio_file_detects_placeholder() -> None:
    assert _args_need_audio_file(("{audio_file}", "--backend", "voxhelm")) is True


def test_args_need_audio_file_ignores_legacy_templates() -> None:
    assert _args_need_audio_file(("--mode", "{mode}", "--output-dir", "{output_dir}")) is False


def test_resolve_audio_file_prefers_inputs_transcription_audio(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    audio_file = workspace / "mix.mp3"
    audio_file.write_bytes(b"audio")
    (workspace / "stem.flac").write_bytes(b"stem")

    resolved = _resolve_audio_file(
        episode_yaml={
            "episode_id": "ep_001",
            "inputs": {"transcription_audio": "mix.mp3"},
            "tracks": [{"track_id": "stem", "path": "stem.flac"}],
            "auphonic": {"tracks": [{"id": "stem", "path": "stem.flac"}]},
        },
        workspace=workspace,
    )

    assert resolved == audio_file.resolve()


def test_resolve_audio_file_ignores_auphonic_inputs(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "mix.mp3").write_bytes(b"audio")

    with pytest.raises(typer.BadParameter, match="inputs.transcription_audio") as excinfo:
        _resolve_audio_file(
            episode_yaml={"episode_id": "ep_001", "auphonic": {"input_file": "mix.mp3"}},
            workspace=workspace,
        )
    assert "auphonic.input_file is no longer used for transcription" in str(excinfo.value)


def test_resolve_audio_file_needs_explicit_mix_for_multiple_stems(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("jochen.flac", "dominik.flac"):
        (workspace / name).write_bytes(b"stem")

    with pytest.raises(typer.BadParameter, match="Set inputs.transcription_audio"):
        _resolve_audio_file(
            episode_yaml={
                "episode_id": "ep_001",
                "tracks": [
                    {"track_id": "jochen", "path": "jochen.flac"},
                    {"track_id": "dominik", "path": "dominik.flac"},
                ],
            },
            workspace=workspace,
        )


def test_resolve_audio_file_uses_single_preferred_track(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    mix_path = media_dir / "mix.wav"
    mix_path.write_bytes(b"audio")
    dialog_path = media_dir / "dialog.wav"
    dialog_path.write_bytes(b"audio")

    resolved = _resolve_audio_file(
        episode_yaml={
            "episode_id": "ep_001",
            "sources": {"reaper_media_dir": str(media_dir)},
            "tracks": [
                {"path": "mix.wav", "role": "mix"},
                {"path": "dialog.wav", "role": "dialog"},
            ],
        },
        workspace=workspace,
    )

    assert resolved == mix_path.resolve()


def test_resolve_audio_file_rejects_multiple_preferred_tracks(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    (media_dir / "mix_a.wav").write_bytes(b"audio")
    (media_dir / "mix_b.wav").write_bytes(b"audio")

    with pytest.raises(typer.BadParameter, match="multiple preferred"):
        _resolve_audio_file(
            episode_yaml={
                "episode_id": "ep_001",
                "sources": {"reaper_media_dir": str(media_dir)},
                "tracks": [
                    {"path": "mix_a.wav", "role": "mix"},
                    {"path": "mix_b.wav", "role": "final"},
                ],
            },
            workspace=workspace,
        )


def test_resolve_audio_file_rejects_missing_audio_metadata(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    with pytest.raises(typer.BadParameter, match="Could not determine a single source audio file"):
        _resolve_audio_file(
            episode_yaml={"episode_id": "ep_001"},
            workspace=workspace,
        )


def test_update_episode_inputs_writes_transcript_paths(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    episode_yaml: dict[str, Any] = {"episode_id": "ep_001", "inputs": {"preexisting": "value"}}
    store.write_episode_yaml(episode_yaml)

    mode_transcript = tmp_path / "transcript" / "draft" / "transcript.txt"
    mode_chapters = tmp_path / "transcript" / "draft" / "chapters.txt"
    default_transcript = tmp_path / "transcript" / "transcript.txt"
    default_chapters = tmp_path / "transcript" / "chapters.txt"

    _update_episode_inputs(
        store=store,
        episode_yaml=episode_yaml,
        mode="draft",
        mode_transcript=mode_transcript,
        mode_chapters=mode_chapters,
        default_transcript=default_transcript,
        default_chapters=default_chapters,
    )

    inputs = episode_yaml["inputs"]
    assert inputs["preexisting"] == "value"
    assert inputs["transcript_draft"] == "transcript/draft/transcript.txt"
    assert inputs["transcript"] == "transcript/transcript.txt"
    assert inputs["chapters_draft"] == "transcript/draft/chapters.txt"
    assert inputs["chapters"] == "transcript/chapters.txt"


def test_write_transcribe_provenance_includes_outputs(tmp_path: Path) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    episode_yaml = {
        "episode_id": "ep_001",
        "sources": {"reaper_media_dir": "/tmp/reaper"},
        "tracks": [{"track_id": "host_main", "path": "Mic A.flac"}],
    }

    mode_dir = tmp_path / "transcript" / "draft"
    mode_dir.mkdir(parents=True)
    (mode_dir / "chapters.txt").write_text("00:00 Intro\n", encoding="utf-8")

    default_transcript = tmp_path / "transcript" / "transcript.txt"
    default_chapters = tmp_path / "transcript" / "chapters.txt"

    _write_transcribe_provenance(
        store=store,
        mode="draft",
        mode_dir=mode_dir,
        command="podcast-transcript",
        args=["--mode", "draft"],
        default_transcript=default_transcript,
        default_chapters=default_chapters,
        episode_yaml=episode_yaml,
    )

    provenance_path = mode_dir / "provenance.json"
    payload = json.loads(provenance_path.read_text(encoding="utf-8"))

    assert payload["version"] == 1
    assert payload["mode"] == "draft"
    assert payload["command"] == "podcast-transcript"
    assert payload["args"] == ["--mode", "draft"]
    assert payload["episode_id"] == "ep_001"
    assert payload["sources"] == {"reaper_media_dir": "/tmp/reaper"}
    assert payload["tracks"] == [{"track_id": "host_main", "path": "Mic A.flac"}]

    outputs = payload["outputs"]
    assert outputs["mode_dir"] == "transcript/draft"
    assert outputs["mode_transcript"] == "transcript/draft/transcript.txt"
    assert outputs["default_transcript"] == "transcript/transcript.txt"
    assert outputs["mode_chapters"] == "transcript/draft/chapters.txt"
    assert outputs["default_chapters"] == "transcript/chapters.txt"

    created_at = payload["created_at"]
    assert isinstance(created_at, str) and created_at
    datetime.fromisoformat(created_at)


def test_run_transcriber_wraps_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd="podcast-transcript", timeout=12.5)

    monkeypatch.setattr(transcribe, "run_cli_process", fake_run)

    with pytest.raises(typer.BadParameter) as exc:
        transcribe._run_transcriber(
            command="podcast-transcript",
            args=[],
            cwd=tmp_path,
            timeout_seconds=12.5,
        )

    assert "timed out" in str(exc.value)


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (subprocess.TimeoutExpired(cmd="podcast-transcript", timeout=12.5), "timed out"),
        (AgentRunnerError("CLI stdout exceeded 8388608 byte limit"), "stdout exceeded"),
    ],
)
def test_run_transcriber_failure_keeps_cleanup_uncertainty(
    failure: Exception, reason: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        failure.add_note("CLI cleanup uncertain; check owned processes before retrying")
        raise failure

    monkeypatch.setattr(transcribe, "run_cli_process", fake_run)

    with pytest.raises(typer.BadParameter) as exc:
        transcribe._run_transcriber(command="podcast-transcript", args=[], cwd=tmp_path, timeout_seconds=12.5)

    assert reason in str(exc.value)
    assert "Cleanup uncertain; check owned processes before retrying." in str(exc.value)


def test_run_transcribe_keeps_legacy_wrapper_args_for_custom_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "episode.yaml").write_text("schema_version: 1\nepisode_id: ep_001\n", encoding="utf-8")

    with (workspace / "episode.yaml").open("a") as episode:
        episode.write("transcription: {language: de, prompt: Python}\n")
    captured: dict[str, object] = {}

    def fake_run_transcriber(
        *,
        command: str,
        args: list[str],
        cwd: Path,
        timeout_seconds: float | None,
        env: dict[str, str] | None = None,
    ) -> None:
        captured["command"] = command
        captured["args"] = args
        captured["cwd"] = cwd
        output_index = args.index("--output-dir") + 1
        output_dir = Path(args[output_index])
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "transcript.txt").write_text("hello", encoding="utf-8")

    monkeypatch.setattr(transcribe, "_run_transcriber", fake_run_transcriber)
    monkeypatch.chdir(tmp_path)

    transcribe.run_transcribe(
        workspace=Path("workspace"),
        mode=transcribe.TranscriptionMode.draft,
        config=transcribe.TranscribeConfig(command="custom-transcriber", args=("--foo", "bar")),
    )

    args = captured["args"]
    assert isinstance(args, list)
    assert args[:4] == [
        "--mode",
        "draft",
        "--output-dir",
        args[3],
    ]
    assert Path(args[3]).parent == workspace.resolve() / "transcript" / "draft"
    assert Path(args[3]).name.startswith(".transcribe-")
    assert args[4:] == ["--foo", "bar"]
    assert captured["cwd"] == workspace.resolve()


def test_run_transcribe_skips_audio_resolution_for_custom_commands_without_audio_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "episode.yaml").write_text("schema_version: 1\nepisode_id: ep_001\n", encoding="utf-8")

    def fake_run_transcriber(
        *,
        command: str,
        args: list[str],
        cwd: Path,
        timeout_seconds: float | None,
        env: dict[str, str] | None = None,
    ) -> None:
        output_dir = Path(args[args.index("--output-dir") + 1])
        (output_dir / "transcript.txt").write_text("legacy custom output", encoding="utf-8")

    monkeypatch.setattr(transcribe, "_run_transcriber", fake_run_transcriber)

    transcribe.run_transcribe(
        workspace=workspace,
        mode=transcribe.TranscriptionMode.draft,
        config=transcribe.TranscribeConfig(command="custom-transcriber"),
    )

    assert (workspace / "transcript" / "draft" / "transcript.txt").read_text(encoding="utf-8") == (
        "legacy custom output"
    )


def _write_podcast_transcript_workspace(workspace: Path, *, audio_name: str, audio_bytes: bytes) -> Path:
    workspace.mkdir(parents=True)
    audio_file = workspace / audio_name
    audio_file.write_bytes(audio_bytes)
    (workspace / "episode.yaml").write_text(
        f"schema_version: 1\nepisode_id: {workspace.name}\ninputs:\n  transcription_audio: {audio_name}\n",
        encoding="utf-8",
    )
    return audio_file


def _podcast_transcript_output(transcript_dir: Path, audio_arg: str) -> Path:
    """Where podcast-transcript >= 0.2.0 writes the plain text for local audio ``audio_arg``.

    Mirrors ``audio.py`` (``get_cache_key``, ``Audio.prefix``, ``Audio.output_path``) independently of
    the code under test: ``<prefix>-<sha256(absolute path)[:12]>/<prefix>.txt``, where ``<prefix>`` is
    the stem cut to 200 UTF-8 bytes at a character boundary.
    """
    path = Path(audio_arg)
    prefix = (path.stem or "episode").encode("utf-8")[:200].decode("utf-8", errors="ignore")
    digest = hashlib.sha256(str(path.expanduser().resolve()).encode("utf-8")).hexdigest()[:12]
    return transcript_dir / f"{prefix}-{digest}" / f"{prefix}.txt"


def _legacy_podcast_transcript_output(transcript_dir: Path, audio_arg: str) -> Path:
    """Where podcast-transcript before 0.2.0 wrote the plain text: ``<stem>/<stem>.txt``."""
    stem = Path(audio_arg).stem
    return transcript_dir / stem / f"{stem}.txt"


def _fake_podcast_transcript(
    captured_envs: list[dict[str, str] | None],
    *,
    text_for: dict[str, str] | None = None,
    write_output: bool = True,
    legacy_layout: bool = False,
) -> Any:
    """Imitate podcast-transcript >= 0.2.0 (or, with ``legacy_layout``, < 0.2.0) writing into ``$TRANSCRIPT_DIR``."""

    def fake_run_transcriber(
        *,
        command: str,
        args: list[str],
        cwd: Path,
        timeout_seconds: float | None,
        env: dict[str, str] | None = None,
    ) -> None:
        captured_envs.append(env)
        if not write_output:
            return
        assert env is not None
        audio_file = Path(args[0])
        layout = _legacy_podcast_transcript_output if legacy_layout else _podcast_transcript_output
        output_path = layout(Path(env["TRANSCRIPT_DIR"]), args[0])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        text = (text_for or {}).get(
            audio_file.read_bytes().decode(), f"transcript of {audio_file.read_bytes().decode()}"
        )
        output_path.write_text(text, encoding="utf-8")

    return fake_run_transcriber


@pytest.mark.parametrize(
    ("hardlink", "first_role", "alias_role"),
    [(False, "master", "mix"), (True, "master", "mix"), (True, "speaker", "final"), (False, "speaker", "speaker")],
)
def test_run_transcribe_counts_track_aliases_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hardlink: bool, first_role: str, alias_role: str
) -> None:
    mix = tmp_path / "mix.wav"
    mix.write_bytes(b"mix")
    alias = mix
    if hardlink:
        alias = tmp_path / "alias.wav"
        alias.hardlink_to(mix)
    tracks = [
        {"track_id": "first", "path": mix.name, "role": first_role},
        {"track_id": "alias", "path": str(alias), "role": alias_role},
    ]
    if alias_role != "speaker":
        (tmp_path / "stem.wav").write_bytes(b"stem")
        tracks.append({"track_id": "stem", "path": "stem.wav", "role": "speaker"})
    EpisodeWorkspaceStore(tmp_path).write_episode_yaml({"schema_version": 1, "episode_id": "ep_001", "tracks": tracks})
    calls: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(calls))

    transcribe.run_transcribe(
        workspace=tmp_path, mode=transcribe.TranscriptionMode.final, config=transcribe.TranscribeConfig()
    )

    assert len(calls) == 1
    assert (tmp_path / "transcript/transcript.txt").read_text() == "transcript of mix"


def test_run_transcribe_requires_choice_for_distinct_masters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tracks = []
    for name in ("first", "second"):
        path = tmp_path / name / "mix.wav"
        path.parent.mkdir()
        path.write_bytes(b"mix")
        tracks.append({"track_id": name, "path": str(path), "role": "master"})
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"schema_version": 1, "episode_id": "ep_001", "tracks": tracks})
    calls: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(calls))

    with pytest.raises(typer.BadParameter, match=r"multiple preferred.*inputs\.transcription_audio"):
        transcribe.run_transcribe(
            workspace=tmp_path, mode=transcribe.TranscriptionMode.final, config=transcribe.TranscribeConfig()
        )
    assert calls == []

    with store.update_episode_yaml() as episode:
        episode["inputs"] = {"transcription_audio": "second/mix.wav"}
    transcribe.run_transcribe(
        workspace=tmp_path, mode=transcribe.TranscriptionMode.final, config=transcribe.TranscribeConfig()
    )
    assert len(calls) == 1
    provenance = json.loads((tmp_path / "transcript/final/provenance.json").read_text())
    assert provenance["args"] == [str((tmp_path / "second/mix.wav").resolve())]


def test_run_transcribe_prefers_explicit_output_dir_to_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")

    def fake_run_transcriber(
        *,
        command: str,
        args: list[str],
        cwd: Path,
        timeout_seconds: float | None,
        env: dict[str, str] | None = None,
    ) -> None:
        output_dir = Path(args[args.index("--output-dir") + 1])
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "transcript.txt").write_text("workspace wins", encoding="utf-8")

        assert env is not None
        output_path = _podcast_transcript_output(Path(env["TRANSCRIPT_DIR"]), str(audio_file.resolve()))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("external transcript", encoding="utf-8")

    monkeypatch.setattr(transcribe, "_run_transcriber", fake_run_transcriber)

    transcribe.run_transcribe(
        workspace=workspace,
        mode=transcribe.TranscriptionMode.draft,
        config=transcribe.TranscribeConfig(command="transcribe", args=("--output-dir", "{output_dir}")),
    )

    assert (workspace / "transcript" / "draft" / "transcript.txt").read_text(encoding="utf-8") == "workspace wins"


def test_run_transcribe_imports_podcast_transcript_plaintext_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(
        transcribe,
        "_run_transcriber",
        _fake_podcast_transcript(envs, text_for={"audio": "hello from podcast-transcript"}),
    )

    transcribe.run_transcribe(
        workspace=workspace,
        mode=transcribe.TranscriptionMode.final,
        config=transcribe.TranscribeConfig(command="transcribe"),
    )

    assert (workspace / "transcript" / "final" / "transcript.txt").read_text(encoding="utf-8") == (
        "hello from podcast-transcript"
    )


def test_run_transcribe_passes_episode_local_content_keyed_transcript_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    monkeypatch.setenv("TRANSCRIPT_DIR", str(tmp_path / "shared-cache"))
    monkeypatch.setenv("TRANSCRIPT_HOME", str(tmp_path / "home"))
    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(envs))

    transcribe.run_transcribe(
        workspace=workspace,
        mode=transcribe.TranscriptionMode.draft,
        config=transcribe.TranscribeConfig(command="podcast-transcript"),
    )

    [env] = envs
    assert env is not None
    expected = (
        workspace.resolve()
        / "transcript"
        / "draft"
        / ".podcast-transcript"
        / hashlib.sha256(b"audio").hexdigest()[:16]
    )
    assert env["TRANSCRIPT_DIR"] == str(expected)
    # Everything else (API keys, TRANSCRIPT_HOME with its .env) is still inherited.
    assert env["TRANSCRIPT_HOME"] == str(tmp_path / "home")
    assert _podcast_transcript_output(expected, str(audio_file.resolve())).exists()


def test_run_transcribe_does_not_set_transcript_dir_for_custom_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "episode.yaml").write_text("schema_version: 1\nepisode_id: ep_001\n", encoding="utf-8")
    envs: list[dict[str, str] | None] = []

    def fake_run_transcriber(
        *,
        command: str,
        args: list[str],
        cwd: Path,
        timeout_seconds: float | None,
        env: dict[str, str] | None = None,
    ) -> None:
        envs.append(env)
        output_dir = Path(args[args.index("--output-dir") + 1])
        (output_dir / "transcript.txt").write_text("custom", encoding="utf-8")

    monkeypatch.setattr(transcribe, "_run_transcriber", fake_run_transcriber)

    transcribe.run_transcribe(
        workspace=workspace,
        mode=transcribe.TranscriptionMode.draft,
        config=transcribe.TranscribeConfig(command="custom-transcriber"),
    )

    assert envs == [None]
    assert not (workspace / "transcript" / "draft" / ".podcast-transcript").exists()


def test_run_transcribe_isolates_episodes_with_same_audio_file_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ep1 = tmp_path / "ep_001"
    ep2 = tmp_path / "ep_002"
    _write_podcast_transcript_workspace(ep1, audio_name="final_mix.wav", audio_bytes=b"episode one")
    _write_podcast_transcript_workspace(ep2, audio_name="final_mix.wav", audio_bytes=b"episode two")
    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(envs))

    for workspace in (ep1, ep2):
        transcribe.run_transcribe(
            workspace=workspace,
            mode=transcribe.TranscriptionMode.draft,
            config=transcribe.TranscribeConfig(command="transcribe"),
        )

    assert (ep1 / "transcript" / "transcript.txt").read_text(encoding="utf-8") == "transcript of episode one"
    assert (ep2 / "transcript" / "transcript.txt").read_text(encoding="utf-8") == "transcript of episode two"
    assert envs[0] is not None and envs[1] is not None
    assert envs[0]["TRANSCRIPT_DIR"] != envs[1]["TRANSCRIPT_DIR"]


def test_run_transcribe_refreshes_transcript_when_audio_content_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"first cut")
    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(envs))

    def run() -> str:
        transcribe.run_transcribe(
            workspace=workspace,
            mode=transcribe.TranscriptionMode.draft,
            config=transcribe.TranscribeConfig(command="transcribe"),
        )
        return (workspace / "transcript" / "draft" / "transcript.txt").read_text(encoding="utf-8")

    assert run() == "transcript of first cut"
    audio_file.write_bytes(b"second cut")
    assert run() == "transcript of second cut"

    assert envs[0] is not None and envs[1] is not None
    cache_root = workspace / "transcript" / "draft" / ".podcast-transcript"
    assert sorted(p.name for p in cache_root.iterdir()) == [Path(envs[1]["TRANSCRIPT_DIR"]).name]


@pytest.mark.parametrize("from_tracks", [False, True], ids=["configured", "track"])
def test_resolve_audio_file_rejects_fifo(tmp_path: Path, from_tracks: bool) -> None:
    audio = tmp_path / "mix.wav"
    os.mkfifo(audio)
    episode: dict[str, Any] = (
        {"tracks": [{"path": audio.name}]} if from_tracks else {"inputs": {"transcription_audio": audio.name}}
    )
    with pytest.raises(typer.BadParameter, match="not a regular file"):
        _resolve_audio_file(episode_yaml=episode, workspace=tmp_path)


def test_audio_swap_at_cache_open_preserves_transcript_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    audio = _write_podcast_transcript_workspace(workspace, audio_name="mix.wav", audio_bytes=b"first cut")
    master = audio.with_name("master.wav")
    audio.rename(master)
    audio.symlink_to(master)
    calls: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(calls))

    def run() -> None:
        transcribe.run_transcribe(
            workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
        )

    run()
    assert calls[0] is not None
    cached = _podcast_transcript_output(Path(calls[0]["TRANSCRIPT_DIR"]), str(master))
    canonical = workspace / "transcript" / "transcript.txt"
    real_open = os.open

    def swap_at_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if path == str(master):
            assert flags & os.O_NONBLOCK  # Fail safely before attempting to open a FIFO.
            master.unlink()
            os.mkfifo(master)
        return real_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", swap_at_open)
        with pytest.raises(typer.BadParameter, match="not a regular file"):
            run()
    assert len(calls) == 1
    assert canonical.read_text() == cached.read_text() == "transcript of first cut"

    master.unlink()
    master.write_bytes(b"second cut")
    run()
    assert canonical.read_text() == "transcript of second cut"


def test_run_transcribe_keeps_old_mode_cache_until_canonical_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    audio = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"first cut")
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript([]))

    def run() -> None:
        transcribe.run_transcribe(
            workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
        )

    run()
    mode_dir = workspace / "transcript" / "draft"
    old_cache = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio)
    old_output = _podcast_transcript_plaintext_path(old_cache, audio)
    prior_files = {
        path: path.read_bytes()
        for path in [
            mode_dir / "transcript.txt",
            mode_dir / "provenance.json",
            mode_dir.parent / "transcript.txt",
            workspace / "episode.yaml",
            old_output,
        ]
    }
    audio.write_bytes(b"second cut")

    def fail_provenance(**kwargs: Any) -> None:
        assert (mode_dir.parent / "transcript.txt").read_text() == "transcript of second cut"
        raise OSError("synthetic provenance failure")

    with monkeypatch.context() as patch:
        patch.setattr(transcribe, "_write_transcribe_provenance", fail_provenance)
        with pytest.raises(OSError, match="synthetic provenance failure"):
            run()

    assert {path: path.read_bytes() for path in prior_files} == prior_files
    run()
    assert not old_cache.exists()
    assert (mode_dir.parent / "transcript.txt").read_text() == "transcript of second cut"


def test_run_transcribe_warns_when_committed_mode_cache_cannot_be_pruned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    workspace = tmp_path / "workspace"
    audio = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"new audio")
    mode_dir = workspace / "transcript" / "draft"
    keep = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio)
    obsolete = keep.parent / "0123456789abcdef"
    obsolete.mkdir(parents=True)
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript([]))
    rmtree = transcribe.shutil.rmtree

    def fail_removal(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == obsolete:
            raise PermissionError("synthetic cache removal failure")
        rmtree(path, *args, **kwargs)

    monkeypatch.setattr(transcribe.shutil, "rmtree", fail_removal)
    transcribe.run_transcribe(
        workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
    )

    captured = capsys.readouterr()
    assert "transcription committed" in captured.err
    assert str(obsolete) in captured.err
    assert "Transcript (draft):" in captured.out
    assert obsolete.is_dir()
    assert (mode_dir / "provenance.json").is_file()
    assert (mode_dir.parent / "transcript.txt").read_text() == "transcript of new audio"


def test_run_transcribe_fails_instead_of_importing_stale_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    mode_dir = workspace / "transcript" / "draft"
    cache_dir = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio_file)
    stale_cache_output = _podcast_transcript_output(cache_dir, str(audio_file.resolve()))
    stale_legacy_cache_output = _legacy_podcast_transcript_output(cache_dir, str(audio_file))
    stale_legacy_cache_output.parent.mkdir(parents=True)
    stale_legacy_cache_output.write_text("stale legacy cache transcript", encoding="utf-8")
    stale_cache_output.parent.mkdir(parents=True)
    stale_cache_output.write_text("stale cache transcript", encoding="utf-8")
    (mode_dir / "transcript.txt").write_text("stale workspace transcript", encoding="utf-8")
    # A transcript sitting in the legacy shared cache must not be picked up either.
    shared = tmp_path / "shared-cache"
    monkeypatch.setenv("TRANSCRIPT_DIR", str(shared))
    legacy_output = _podcast_transcript_output(shared, str(audio_file.resolve()))
    legacy_output.parent.mkdir(parents=True)
    legacy_output.write_text("other episode transcript", encoding="utf-8")

    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(envs, write_output=False))

    with pytest.raises(typer.BadParameter, match="Missing transcript output") as excinfo:
        transcribe.run_transcribe(
            workspace=workspace,
            mode=transcribe.TranscriptionMode.draft,
            config=transcribe.TranscribeConfig(command="transcribe"),
        )

    assert str(cache_dir) in str(excinfo.value)
    assert not stale_cache_output.exists()
    assert not stale_legacy_cache_output.exists()
    assert (mode_dir / "transcript.txt").read_text() == "stale workspace transcript"


@pytest.mark.parametrize(
    "audio_name",
    [
        pytest.param("Folge 72 – Grüße.mp3", id="umlaut"),
        # 199 ASCII bytes followed by two-byte characters: the 200-byte cut falls inside "ä" and drops it.
        pytest.param("a" * 199 + "ä" * 20 + ".mp3", id="long-name-cut-at-character-boundary"),
        pytest.param("episode.final.mp3", id="dotted-stem"),
    ],
)
def test_run_transcribe_imports_podcast_transcript_0_2_layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    audio_name: str,
) -> None:
    workspace = tmp_path / "workspace"
    _write_podcast_transcript_workspace(workspace, audio_name=audio_name, audio_bytes=b"audio")
    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(envs, text_for={"audio": "0.2 text"}))

    transcribe.run_transcribe(
        workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
    )

    assert (workspace / "transcript" / "draft" / "transcript.txt").read_text(encoding="utf-8") == "0.2 text"
    assert envs[0] is not None
    [output_dir] = [p for p in Path(envs[0]["TRANSCRIPT_DIR"]).iterdir() if p.is_dir()]
    assert len(output_dir.name.encode("utf-8")) <= 213


def test_podcast_transcript_prefix_cuts_at_utf8_character_boundary() -> None:
    assert _podcast_transcript_prefix(Path("a" * 199 + "ä" * 20 + ".mp3")) == "a" * 199
    assert _podcast_transcript_prefix(Path("ä" * 150 + ".wav")) == "ä" * 100
    assert _podcast_transcript_prefix(Path("Grüße.final.mp3")) == "Grüße.final"


def test_podcast_transcript_plaintext_path_matches_decomposed_directory_name(tmp_path: Path) -> None:
    import unicodedata

    audio = Path(unicodedata.normalize("NFC", "Grüße.mp3"))
    prefix = unicodedata.normalize("NFD", "Grüße")
    output = tmp_path / f"{prefix}-0123456789ab" / f"{prefix}.txt"
    output.parent.mkdir()
    output.write_text("text", encoding="utf-8")

    assert _podcast_transcript_plaintext_path(tmp_path, audio).read_text(encoding="utf-8") == "text"


def test_run_transcribe_still_imports_pre_0_2_podcast_transcript_layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    monkeypatch.setattr(
        transcribe,
        "_run_transcriber",
        _fake_podcast_transcript([], text_for={"audio": "legacy text"}, legacy_layout=True),
    )

    transcribe.run_transcribe(
        workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
    )

    assert (workspace / "transcript" / "draft" / "transcript.txt").read_text(encoding="utf-8") == "legacy text"


def test_run_transcribe_rejects_ambiguous_podcast_transcript_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    mode_dir = workspace / "transcript" / "draft"
    mode_dir.mkdir(parents=True)
    (mode_dir / "transcript.txt").write_text("published transcript", encoding="utf-8")

    def two_outputs(*, env: dict[str, str] | None = None, **kwargs: Any) -> None:
        assert env is not None
        transcript_dir = Path(env["TRANSCRIPT_DIR"])
        for output in (
            _podcast_transcript_output(transcript_dir, str(audio_file.resolve())),
            transcript_dir / "mix-0123456789ab" / "mix.txt",
        ):
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text("one of two", encoding="utf-8")

    monkeypatch.setattr(transcribe, "_run_transcriber", two_outputs)

    with pytest.raises(typer.BadParameter, match="Ambiguous transcript output") as excinfo:
        transcribe.run_transcribe(
            workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
        )

    cache_dir = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio_file)
    assert str(cache_dir) in str(excinfo.value)
    assert "mix-0123456789ab" in str(excinfo.value)
    assert (mode_dir / "transcript.txt").read_text(encoding="utf-8") == "published transcript"


def test_run_transcribe_clears_plaintext_of_every_layout_before_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Output a moved audio path left behind (other hash) must not make this run's output ambiguous."""
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    mode_dir = workspace / "transcript" / "draft"
    cache_dir = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio_file)
    earlier = cache_dir / "mix-0123456789ab" / "mix.txt"
    earlier.parent.mkdir(parents=True)
    earlier.write_text("from an earlier audio path", encoding="utf-8")
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript([]))

    transcribe.run_transcribe(
        workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
    )

    assert not earlier.exists()
    assert (mode_dir / "transcript.txt").read_text(encoding="utf-8") == "transcript of audio"


def test_run_transcribe_prefers_0_2_layout_over_legacy_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    current_fake = _fake_podcast_transcript([], text_for={"audio": "current layout"})

    def both_layouts(*, env: dict[str, str] | None = None, **kwargs: Any) -> None:
        assert env is not None
        legacy = _legacy_podcast_transcript_output(Path(env["TRANSCRIPT_DIR"]), str(audio_file))
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_text("legacy layout", encoding="utf-8")
        current_fake(env=env, **kwargs)

    monkeypatch.setattr(transcribe, "_run_transcriber", both_layouts)

    transcribe.run_transcribe(
        workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
    )

    assert (workspace / "transcript" / "draft" / "transcript.txt").read_text(encoding="utf-8") == "current layout"


def test_run_transcribe_ignores_overlong_legacy_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A 252-byte stem fits as "<stem>.au" (255 bytes) but not as the legacy "<stem>.txt" (256 bytes).
    audio_name = "b" * 252 + ".au"
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name=audio_name, audio_bytes=b"audio")
    mode_dir = workspace / "transcript" / "draft"
    cache_dir = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio_file)
    (cache_dir / audio_file.stem).mkdir(parents=True)
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript([]))

    transcribe.run_transcribe(
        workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
    )

    assert (mode_dir / "transcript.txt").read_text(encoding="utf-8") == "transcript of audio"


def test_run_transcribe_refuses_symlink_inside_podcast_transcript_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    mode_dir = workspace / "transcript" / "draft"
    cache_dir = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio_file)
    cache_dir.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mix.txt").write_text("outside transcript", encoding="utf-8")
    (cache_dir / "mix-0123456789ab").symlink_to(outside, target_is_directory=True)
    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(envs))

    with pytest.raises(typer.BadParameter, match="must not contain symlinks"):
        transcribe.run_transcribe(
            workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
        )

    assert envs == []
    assert (outside / "mix.txt").read_text(encoding="utf-8") == "outside transcript"


def test_run_transcribe_never_imports_through_symlinks_written_during_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    mode_dir = workspace / "transcript" / "draft"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "mix.txt").write_text("outside transcript", encoding="utf-8")

    def link_outputs(*, env: dict[str, str] | None = None, **kwargs: Any) -> None:
        assert env is not None
        cache_dir = Path(env["TRANSCRIPT_DIR"])
        (cache_dir / "mix-0123456789ab").symlink_to(outside, target_is_directory=True)
        (cache_dir / "mix").symlink_to(outside, target_is_directory=True)
        linked_file_dir = cache_dir / "mix-ba9876543210"
        linked_file_dir.mkdir()
        (linked_file_dir / "mix.txt").symlink_to(outside / "mix.txt")

    monkeypatch.setattr(transcribe, "_run_transcriber", link_outputs)

    with pytest.raises(typer.BadParameter, match="Missing transcript output"):
        transcribe.run_transcribe(
            workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
        )

    assert (outside / "mix.txt").read_text(encoding="utf-8") == "outside transcript"
    assert not (mode_dir / "transcript.txt").exists()


@pytest.mark.parametrize("linked", ["cache_root", "cache_dir", "dangling_cache_root"])
def test_run_transcribe_refuses_symlinked_podcast_transcript_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    linked: str,
) -> None:
    workspace = tmp_path / "workspace"
    audio_file = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    mode_dir = workspace / "transcript" / "draft"
    cache_dir = transcribe._podcast_transcript_cache_dir(mode_dir=mode_dir.resolve(), audio_file=audio_file)
    outside = tmp_path / "outside"
    outside.mkdir()
    # Output podcast-transcript would have left there; it must survive the refused run.
    outside_output = _podcast_transcript_output(outside, str(audio_file.resolve()))
    outside_output.parent.mkdir()
    outside_output.write_text("outside transcript", encoding="utf-8")
    before = sorted(outside.rglob("*"))
    cache_dir.parent.parent.mkdir(parents=True)
    if linked == "cache_dir":
        cache_dir.parent.mkdir()
        cache_dir.symlink_to(outside, target_is_directory=True)
    else:
        target = outside if linked == "cache_root" else tmp_path / "missing"
        cache_dir.parent.symlink_to(target, target_is_directory=True)
    envs: list[dict[str, str] | None] = []
    monkeypatch.setattr(transcribe, "_run_transcriber", _fake_podcast_transcript(envs))

    with pytest.raises(typer.BadParameter, match="real directory, not a symlink"):
        transcribe.run_transcribe(
            workspace=workspace, mode=transcribe.TranscriptionMode.draft, config=transcribe.TranscribeConfig()
        )

    assert envs == []
    assert sorted(outside.rglob("*")) == before
    assert outside_output.read_text(encoding="utf-8") == "outside transcript"
    assert not (tmp_path / "missing").exists()


def test_podcast_transcript_candidates_skip_dot_segment_legacy_stem(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # Before Python 3.14 an audio file named "...wav" has stem "..", as this path has on every version;
    # the legacy path <stem>/<stem>.txt would then leave the cache.
    (tmp_path / "...txt").write_text("unrelated", encoding="utf-8")
    audio = Path("/audio/..")

    assert transcribe._podcast_transcript_plaintext_candidates(cache_dir, audio) == ([], [])


@pytest.mark.parametrize(
    ("stdout", "stderr", "reason"),
    [
        ("Error during transcription: model missing", "", "Error during transcription: model missing"),
        ("Error during transcription: model missing", " \n", "Error during transcription: model missing"),
        ("", "wrong option", "wrong option"),
        ("Error: model missing\n", "Source may be incomplete\n", "Source may be incomplete\nError: model missing"),
        ("x" * 5000 + "END\n", "", "x" * 4093 + "END"),
        ("x" * 5000 + "OUT\n", "y" * 5000 + "ERR\n", "y" * 4093 + "ERR\n" + "x" * 4093 + "OUT"),
        ("", "", ""),
    ],
    ids=["stdout", "blank-stderr", "stderr", "warning-and-reason", "long-stdout", "both-long", "silent"],
)
def test_failed_transcriber_names_the_reason(tmp_path: Path, stdout: str, stderr: str, reason: str) -> None:
    import sys

    script = "import sys; sys.stdout.write(sys.argv[1]); sys.stderr.write(sys.argv[2]); sys.exit(1)"
    with pytest.raises(typer.BadParameter) as caught:
        transcribe._run_transcriber(
            command=sys.executable,
            args=["-c", script, stdout, stderr],
            cwd=tmp_path,
            timeout_seconds=HANG_GUARD_SECONDS,
        )
    assert str(caught.value) == f"Transcribe command failed with exit code 1. {reason}".rstrip()


@pytest.mark.parametrize(
    ("stderr", "shown"),
    [
        ("The source audio may be incomplete\n", "The source audio may be incomplete\n"),
        ("x" * 5000 + "END\n", "x" * 4093 + "END\n"),
        (" \n", ""),
    ],
    ids=["warning", "long", "blank"],
)
def test_successful_transcriber_shows_its_warnings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], stderr: str, shown: str
) -> None:
    import sys

    script = "import sys; print('progress'); sys.stderr.write(sys.argv[1])"
    transcribe._run_transcriber(
        command=sys.executable, args=["-c", script, stderr], cwd=tmp_path, timeout_seconds=HANG_GUARD_SECONDS
    )
    captured = capsys.readouterr()
    assert captured.err == shown
    assert captured.out == ""


def test_run_transcriber_tolerates_non_utf8_progress_output(tmp_path: Path) -> None:
    import sys

    transcribe._run_transcriber(
        command=sys.executable,
        args=["-c", 'import os; os.write(1, b"50% \\xe4\\n")'],
        cwd=tmp_path,
        timeout_seconds=HANG_GUARD_SECONDS,
    )


@pytest.mark.parametrize(
    ("command", "args", "expected", "language", "prompt"),
    [
        ("transcribe", (), ["--language=de", "--prompt=-Jochen {Python}"], "de", "-Jochen {Python}"),
        (
            "podcast-transcript",
            ("--language", "en"),
            ["--language", "en", "--prompt=-Jochen {Python}"],
            "en",
            "-Jochen {Python}",
        ),
        ("transcribe", ("--lang", "fr", "--prom="), ["--lang", "fr", "--prom="], "fr", ""),
        ("transcribe", ("--prompt=CLI", "--"), ["--prompt=CLI", "--language=de", "--"], "de", "CLI"),
    ],
)
def test_episode_transcription_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    args: tuple[str, ...],
    expected: list[str],
    language: str,
    prompt: str,
) -> None:
    workspace = tmp_path / "workspace"
    audio = _write_podcast_transcript_workspace(workspace, audio_name="mix.mp3", audio_bytes=b"audio")
    with (workspace / "episode.yaml").open("a") as episode:
        episode.write('transcription: {language: de, prompt: "-Jochen {Python}"}\n')

    def fake_run_transcriber(*, args: list[str], **kwargs: Any) -> None:
        assert args == [str(audio), *expected]
        output = _podcast_transcript_output(Path(kwargs["env"]["TRANSCRIPT_DIR"]), str(audio))
        output.parent.mkdir(parents=True)
        output.write_text("spoken text")

    monkeypatch.setattr(transcribe, "_run_transcriber", fake_run_transcriber)
    transcribe.run_transcribe(
        workspace=workspace,
        mode=transcribe.TranscriptionMode.draft,
        config=transcribe.TranscribeConfig(command=command, args=args),
    )
    receipt = json.loads((workspace / "transcript/draft/provenance.json").read_text())
    assert receipt["transcription"] == {"language": language, "prompt": prompt}


def _run_mode(store: EpisodeWorkspaceStore, mode: transcribe.TranscriptionMode) -> None:
    transcribe.run_transcribe(
        workspace=store.layout.root, mode=mode, config=transcribe.TranscribeConfig(command="synthetic")
    )


@pytest.mark.parametrize("concurrent_final", [False, True], ids=["saved-edit", "final-publication"])
def test_failed_draft_preserves_concurrent_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, concurrent_final: bool
) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    draft = transcribe.TranscriptionMode.draft
    final = transcribe.TranscriptionMode.final
    draft_text = "previous draft"
    failing = Event()
    checked_lock = Event()

    def prepare(*, args: list[str], **kwargs: Any) -> None:
        mode = args[args.index("--mode") + 1]
        text = draft_text if mode == "draft" else "finished final"
        target = Path(args[args.index("--output-dir") + 1])
        (target / "transcript.txt").write_text(text)
        (target / "chapters.txt").write_text(f"chapter for {text}")

    monkeypatch.setattr(transcribe, "_run_transcriber", prepare)
    _run_mode(store, draft)
    root = store.layout.transcript_dir
    previous = {p: p.read_bytes() for p in (root / "draft").iterdir() if p.is_file()}
    draft_text = "failed draft"
    provenance = transcribe._write_transcribe_provenance

    def other_writer() -> None:
        assert failing.wait(HANG_GUARD_SECONDS)
        # If publication already unlocked, finish the other commit before rollback.
        # Otherwise acknowledge contention, then let the real store wait for rollback.
        fd = os.open(tmp_path, os.O_RDONLY)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                checked_lock.set()
        finally:
            os.close(fd)
        if concurrent_final:
            _run_mode(store, final)
        else:
            with store.update_episode_yaml() as data:
                data["hosts"] = ["Saved host"]
            assert store.read_episode_yaml()["hosts"] == ["Saved host"]
        checked_lock.set()

    def fail_draft(**kwargs: Any) -> None:
        if kwargs["mode"] == "draft":
            failing.set()
            assert checked_lock.wait(HANG_GUARD_SECONDS)
            raise OSError("draft provenance failed")
        provenance(**kwargs)

    monkeypatch.setattr(transcribe, "_write_transcribe_provenance", fail_draft)
    with ThreadPoolExecutor(max_workers=1) as pool:
        other = pool.submit(other_writer)
        with pytest.raises(OSError, match="draft provenance failed"):
            _run_mode(store, draft)
        other.result(timeout=HANG_GUARD_SECONDS)

    assert all(p.read_bytes() == data for p, data in previous.items())
    episode = store.read_episode_yaml()
    inputs = episode["inputs"]
    expected = "finished final" if concurrent_final else "previous draft"
    mode = final if concurrent_final else draft
    if not concurrent_final:
        assert episode["hosts"] == ["Saved host"]
    receipt = json.loads((root / mode / "provenance.json").read_text())
    assert receipt["mode"] == mode
    for name, content in [("transcript", expected), ("chapters", f"chapter for {expected}")]:
        for pointer, output in [(name, f"default_{name}"), (f"{name}_{mode}", f"mode_{name}")]:
            assert inputs[pointer] == receipt["outputs"][output]
            assert (tmp_path / inputs[pointer]).read_text() == content


def test_staged_chapters_must_be_a_regular_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = EpisodeWorkspaceStore(tmp_path)
    store.write_episode_yaml({"episode_id": "synthetic"})
    fifos: list[Path] = []

    def write_fifo_chapters(*, args: list[str], **kwargs: Any) -> None:
        target = Path(args[args.index("--output-dir") + 1])
        (target / "transcript.txt").write_text("spoken text")
        os.mkfifo(target / "chapters.txt")
        fifos.append(target / "chapters.txt")

    monkeypatch.setattr(transcribe, "_run_transcriber", write_fifo_chapters)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            _run_mode(store, transcribe.TranscriptionMode.draft)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    worker = Thread(target=run, daemon=True)
    worker.start()
    worker.join(HANG_GUARD_SECONDS)
    if worker.is_alive():
        # Release the blocked reader before failing so the test run does not hang.
        with open(fifos[0], "w"):
            pass
        worker.join(HANG_GUARD_SECONDS)
        pytest.fail("publication blocked on a FIFO chapters output")
    assert not errors

    root = store.layout.transcript_dir
    assert (root / "transcript.txt").read_text() == "spoken text"
    assert not (root / "chapters.txt").exists()
    assert "chapters" not in store.read_episode_yaml()["inputs"]
