from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from string import Formatter
from tempfile import TemporaryDirectory
from typing import Any

import typer

from podcast_pipeline.agent_runners import CLI_DIAGNOSTIC_LIMIT, AgentRunnerError, run_cli_process
from podcast_pipeline.workspace_store import (
    EpisodeWorkspaceStore,
    WorkspaceStoreError,
    atomic_write_text,
    preserve_files,
)


class TranscriptionMode(StrEnum):
    draft = "draft"
    final = "final"


_LEGACY_DEFAULT_TRANSCRIBE_ARGS: tuple[str, ...] = ("--mode", "{mode}", "--output-dir", "{output_dir}")
_PODCAST_TRANSCRIPT_DEFAULT_ARGS: tuple[str, ...] = ("{audio_file}",)
_PODCAST_TRANSCRIPT_COMMAND_NAMES = {"transcribe", "podcast-transcript"}
_PREFERRED_AUDIO_TRACK_ROLES = {"mix", "master", "final", "mixdown"}
# podcast-transcript keys its whole cache (copied audio, resampled audio, chunks, chunk
# transcripts, plain text) by the audio file *stem*. Pointing it at a shared cache would let
# two episodes whose masters share a file name (e.g. ``final_mix.wav``) read each other's
# transcript, so every run gets a cache directory inside the episode workspace, keyed by a
# hash of the audio content.
_PODCAST_TRANSCRIPT_CACHE_DIRNAME = ".podcast-transcript"
_AUDIO_HASH_PREFIX_LENGTH = 16
_AUDIO_HASH_DIR_PATTERN = re.compile(rf"^[0-9a-f]{{{_AUDIO_HASH_PREFIX_LENGTH}}}$")
# podcast-transcript >= 0.2.0 output layout (``audio.py``: ``get_cache_key``, ``Audio.prefix``,
# ``Audio.output_path``): ``$TRANSCRIPT_DIR/<prefix>-<12 hex>/<prefix>.txt``, where ``<prefix>`` is
# the audio file stem cut to 200 UTF-8 bytes at a character boundary and the hex digits are a hash
# of the absolute audio path. Releases before 0.2.0 wrote ``$TRANSCRIPT_DIR/<stem>/<stem>.txt``.
_PODCAST_TRANSCRIPT_PREFIX_MAX_BYTES = 200
_PODCAST_TRANSCRIPT_KEY_HASH_LENGTH = 12
_HASH_READ_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class TranscribeConfig:
    command: str = "transcribe"
    args: tuple[str, ...] | None = None
    timeout_seconds: float | None = 7200.0


def _transcription_timeout(value: float | None) -> float:
    timeout = 7200.0 if value is None else value
    if not math.isfinite(timeout) or timeout <= 0:
        raise typer.BadParameter("transcription timeout must be finite and positive")
    return timeout


def run_transcribe(
    *,
    workspace: Path,
    mode: TranscriptionMode,
    config: TranscribeConfig,
) -> None:
    timeout = _transcription_timeout(config.timeout_seconds)
    workspace = workspace.expanduser()
    if not workspace.exists():
        raise typer.BadParameter(f"workspace does not exist: {workspace}")
    if not workspace.is_dir():
        raise typer.BadParameter(f"workspace is not a directory: {workspace}")
    workspace = workspace.resolve()

    store = EpisodeWorkspaceStore(workspace)
    try:
        episode_yaml = store.read_episode_yaml()
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"episode.yaml not found in {workspace}") from exc
    except WorkspaceStoreError as exc:
        raise typer.BadParameter(str(exc)) from exc

    command = _validate_command(config.command)
    transcript_root = store.layout.transcript_dir
    transcript_root.mkdir(parents=True, exist_ok=True)
    mode_dir = transcript_root / mode.value
    mode_dir.mkdir(parents=True, exist_ok=True)

    _args, audio_file, rendered_args = _prepare_transcriber_invocation(
        command=command,
        config=config,
        episode_yaml=episode_yaml,
        mode=mode.value,
        mode_dir=mode_dir,
        workspace=workspace,
    )

    mode_transcript = mode_dir / "transcript.txt"
    with preserve_files([mode_transcript, mode_dir / "chapters.txt"]):
        cache_dir = _run_transcriber_for_mode(
            command=command,
            rendered_args=rendered_args,
            template_args=_args,
            audio_file=audio_file,
            mode_dir=mode_dir,
            mode_transcript=mode_transcript,
            workspace=workspace,
            timeout_seconds=timeout,
        )
        if not mode_transcript.exists():
            raise typer.BadParameter(f"Missing transcript output at {mode_transcript}")
        if mode_transcript.stat().st_size == 0:
            raise typer.BadParameter(f"Transcript output is empty: {mode_transcript}")

        _publish_canonical_transcription(
            store=store,
            mode_dir=mode_dir,
            mode=mode.value,
            command=command,
            rendered_args=rendered_args,
            episode_yaml=episode_yaml,
        )

    if cache_dir is not None:
        _prune_stale_podcast_transcript_caches(keep=cache_dir)

    typer.echo(f"Workspace: {workspace}")
    typer.echo(f"Transcript ({mode.value}): {mode_transcript}")


def _publish_canonical_transcription(
    *,
    store: EpisodeWorkspaceStore,
    mode_dir: Path,
    mode: str,
    command: str,
    rendered_args: list[str],
    episode_yaml: dict[str, Any],
) -> None:
    transcript_root = store.layout.transcript_dir
    mode_transcript = mode_dir / "transcript.txt"
    mode_chapters = mode_dir / "chapters.txt"
    default_transcript = transcript_root / "transcript.txt"
    canonical_chapters = transcript_root / "chapters.txt"
    # Validate the complete mode result before changing any canonical output.
    try:
        text = mode_transcript.read_bytes().decode("utf-8")
        chapter_text = mode_chapters.read_bytes().decode("utf-8") if mode_chapters.exists() else None
    except UnicodeError as exc:
        raise typer.BadParameter("Transcript and chapter output must be UTF-8 text") from exc
    if not text.strip():
        raise typer.BadParameter("Transcript output is empty")
    default_chapters = canonical_chapters if chapter_text is not None else None
    with preserve_files(
        [default_transcript, canonical_chapters, store.layout.episode_yaml, mode_dir / "provenance.json"]
    ):
        atomic_write_text(default_transcript, text)
        if chapter_text is not None:
            atomic_write_text(canonical_chapters, chapter_text)
        else:
            canonical_chapters.unlink(missing_ok=True)
        _update_episode_inputs(
            store=store,
            episode_yaml=episode_yaml,
            mode=mode,
            mode_transcript=mode_transcript,
            mode_chapters=mode_chapters if chapter_text is not None else None,
            default_transcript=default_transcript,
            default_chapters=default_chapters,
        )
        _write_transcribe_provenance(
            store=store,
            mode=mode,
            mode_dir=mode_dir,
            command=command,
            args=rendered_args,
            default_transcript=default_transcript,
            default_chapters=default_chapters,
            episode_yaml=episode_yaml,
        )


def _run_transcriber_for_mode(
    *,
    command: str,
    rendered_args: list[str],
    template_args: tuple[str, ...],
    audio_file: Path | None,
    mode_dir: Path,
    mode_transcript: Path,
    workspace: Path,
    timeout_seconds: float | None,
) -> Path | None:
    """Run the transcriber; for podcast-transcript, import its output from an episode-local cache.

    Returns the podcast-transcript cache directory used for this run, if any.
    """
    cache_dir: Path | None = None
    env: dict[str, str] | None = None
    workspace_output_before: tuple[int, int, int] | None = None
    if audio_file is not None and _uses_podcast_transcript(command):
        cache_dir = _prepare_podcast_transcript_cache(mode_dir=mode_dir, audio_file=audio_file)
        workspace_output_before = _file_signature(mode_transcript)
        env = {**os.environ, "TRANSCRIPT_DIR": str(cache_dir)}

    if cache_dir is None:
        # Custom commands must write into this invocation's fresh output directory.
        with TemporaryDirectory(prefix=".transcribe-", dir=mode_dir) as staging:
            staged = Path(staging)
            staged_args = _render_args(
                template_args,
                mode=mode_dir.name,
                output_dir=staged,
                workspace=workspace,
                audio_file=audio_file,
            )
            _run_transcriber(
                command=command,
                args=staged_args,
                cwd=workspace,
                timeout_seconds=timeout_seconds,
                env=env,
            )
            output = staged / "transcript.txt"
            if not output.is_file():
                raise typer.BadParameter(f"Missing transcript output at {output}")
            try:
                text = output.read_text(encoding="utf-8")
                chapters = staged / "chapters.txt"
                chapter_text = chapters.read_text(encoding="utf-8") if chapters.is_file() else None
            except UnicodeError as exc:
                raise typer.BadParameter("Transcript and chapter output must be UTF-8 text") from exc
            if not text.strip():
                raise typer.BadParameter("Transcript output is empty")
            atomic_write_text(mode_transcript, text)
            if chapter_text is not None:
                atomic_write_text(mode_dir / "chapters.txt", chapter_text)
            else:
                (mode_dir / "chapters.txt").unlink(missing_ok=True)
    else:
        # Only chapters emitted by this invocation may accompany its transcript.
        (mode_dir / "chapters.txt").unlink(missing_ok=True)
        _run_transcriber(
            command=command,
            args=rendered_args,
            cwd=workspace,
            timeout_seconds=timeout_seconds,
            env=env,
        )

    if cache_dir is not None and audio_file is not None:
        if _file_signature(mode_transcript) == workspace_output_before:
            # The transcriber did not write the workspace transcript itself during this run,
            # so this run's podcast-transcript output is the only valid source. Any existing
            # file is from an earlier run (possibly for different audio) and is discarded.
            mode_transcript.unlink(missing_ok=True)
            _import_podcast_transcript_output(
                cache_dir=cache_dir,
                audio_file=audio_file,
                transcript_path=mode_transcript,
            )
    return cache_dir


def _prepare_podcast_transcript_cache(*, mode_dir: Path, audio_file: Path) -> Path:
    """Create this audio's episode-local ``TRANSCRIPT_DIR`` and clear plain text left by earlier runs."""
    cache_dir = _podcast_transcript_cache_dir(mode_dir=mode_dir, audio_file=audio_file)
    for path in (cache_dir.parent, cache_dir):
        # Cleanup, import and podcast-transcript itself must stay inside the episode cache the pipeline created:
        # never create through a link, and refuse one that appeared meanwhile. The workspace belongs to the
        # user running the pipeline, so a link swapped in after this check is outside the threat model.
        if path.is_symlink():
            raise typer.BadParameter(f"podcast-transcript cache must be a real directory, not a symlink: {path}")
        path.mkdir(parents=True, exist_ok=True)
        if not _is_real(path, stat.S_ISDIR):
            raise typer.BadParameter(f"podcast-transcript cache must be a real directory, not a symlink: {path}")
    # podcast-transcript works in (and deletes inside) its ``<name>-<12 hex>`` directories, so none may be a link.
    for entry in cache_dir.iterdir():
        if entry.is_symlink():
            raise typer.BadParameter(f"podcast-transcript cache must not contain symlinks: {entry}")
    # A plain-text file left over from an earlier run must never be imported in place of
    # this run's output; podcast-transcript regenerates it from its cached chunks.
    current, legacy = _podcast_transcript_plaintext_candidates(cache_dir, audio_file)
    for stale in current + legacy:
        stale.unlink(missing_ok=True)
    return cache_dir


def _validate_command(command: str) -> str:
    value = command.strip()
    if not value:
        raise typer.BadParameter("transcribe command must be non-empty")
    if any(ch.isspace() for ch in value):
        raise typer.BadParameter("transcribe command must not contain whitespace; use --arg for extra flags")
    return value


def _default_args_for_command(command: str) -> tuple[str, ...]:
    if _uses_podcast_transcript(command):
        return _PODCAST_TRANSCRIPT_DEFAULT_ARGS
    return _LEGACY_DEFAULT_TRANSCRIBE_ARGS


def _prepare_transcriber_invocation(
    *,
    command: str,
    config: TranscribeConfig,
    episode_yaml: dict[str, Any],
    mode: str,
    mode_dir: Path,
    workspace: Path,
) -> tuple[tuple[str, ...], Path | None, list[str]]:
    if config.args is None:
        args = _default_args_for_command(command)
    else:
        args = _default_args_for_command(command) + config.args

    audio_file: Path | None = None
    if _args_need_audio_file(args):
        audio_file = _resolve_audio_file(episode_yaml=episode_yaml, workspace=workspace)

    rendered_args = _render_args(
        args,
        mode=mode,
        output_dir=mode_dir,
        workspace=workspace,
        audio_file=audio_file,
    )
    settings = episode_yaml.get("transcription")
    if _uses_podcast_transcript(command) and settings:
        overrides = _transcription_options(rendered_args)
        defaults = [
            f"--{name}={settings[name]}"
            for name in ("language", "prompt")
            if settings.get(name) is not None and name not in overrides
        ]
        end = rendered_args.index("--") if "--" in rendered_args else len(rendered_args)
        rendered_args[end:end] = defaults
    return args, audio_file, rendered_args


def _transcription_options(args: list[str]) -> dict[str, str]:
    """Read explicit podcast-transcript options in order, as accepted by argparse."""
    options = {}
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            break
        flag, equals, value = token.partition("=")
        # argparse accepts unique long-option prefixes. --pro is ambiguous
        # with --processors, so --prom is the shortest accepted prompt flag.
        if flag.startswith("--l") and "--language".startswith(flag):
            name = "language"
        elif flag.startswith("--prom") and "--prompt".startswith(flag):
            name = "prompt"
        else:
            continue
        options[name] = value if equals else next(tokens, "")
    return options


def _args_need_audio_file(args: tuple[str, ...]) -> bool:
    formatter = Formatter()
    for raw in args:
        for _literal, field_name, _format_spec, _conversion in formatter.parse(raw):
            if field_name == "audio_file":
                return True
    return False


def _render_args(
    args: tuple[str, ...],
    *,
    mode: str,
    output_dir: Path,
    workspace: Path,
    audio_file: Path | None,
) -> list[str]:
    rendered: list[str] = []
    mapping = {
        "mode": mode,
        "output_dir": str(output_dir),
        "workspace": str(workspace),
    }
    if audio_file is not None:
        mapping["audio_file"] = str(audio_file)
    for raw in args:
        try:
            rendered.append(raw.format(**mapping))
        except KeyError as exc:
            raise typer.BadParameter(f"Unknown placeholder in transcribe args: {raw}") from exc
    return rendered


def _run_transcriber(
    *,
    command: str,
    args: list[str],
    cwd: Path,
    timeout_seconds: float | None,
    env: dict[str, str] | None = None,
) -> None:
    try:
        result = run_cli_process(
            [command, *args],
            input="",
            cwd=str(cwd),
            timeout=_transcription_timeout(timeout_seconds),
            env=env,
            strict_stdout=False,
        )
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"Transcribe command not found: {command}") from exc
    except AgentRunnerError as exc:
        raise typer.BadParameter(str(exc)) from exc
    except subprocess.TimeoutExpired as exc:
        cleanup = " Cleanup uncertain; check owned processes before retrying." if getattr(exc, "__notes__", []) else ""
        raise typer.BadParameter(f"Transcribe command timed out after {exc.timeout} seconds.{cleanup}") from exc

    if result.returncode != 0:
        detail = (result.stderr or "")[-CLI_DIAGNOSTIC_LIMIT:].strip()
        if detail:
            detail = f" {detail}"
        raise typer.BadParameter(f"Transcribe command failed with exit code {result.returncode}.{detail}")


def _resolve_audio_file(
    *,
    episode_yaml: dict[str, Any],
    workspace: Path,
) -> Path:
    # Transcription needs one audio file (typically a master mix exported for this purpose). It never
    # reads the Auphonic inputs: Auphonic gets the per-speaker stems, a master mix is never sent there.
    inputs = episode_yaml.get("inputs")
    if isinstance(inputs, dict) and inputs.get("transcription_audio") is not None:
        return _resolve_declared_audio_path(
            inputs["transcription_audio"],
            source="inputs.transcription_audio",
            workspace=workspace,
        )

    from_tracks = _resolve_audio_file_from_tracks(episode_yaml=episode_yaml, workspace=workspace)
    if from_tracks is not None:
        return from_tracks

    raise typer.BadParameter(
        "Could not determine a single source audio file. Set inputs.transcription_audio in episode.yaml "
        "(for example a master mix exported for transcription) or provide one preferred "
        "mix/master/final track." + _legacy_auphonic_input_hint(episode_yaml)
    )


def _legacy_auphonic_input_hint(episode_yaml: dict[str, Any]) -> str:
    auphonic = episode_yaml.get("auphonic")
    if isinstance(auphonic, dict) and (auphonic.get("input_file") or auphonic.get("input_files")):
        return (
            " auphonic.input_file is no longer used for transcription; move that path to inputs.transcription_audio."
        )
    return ""


def _resolve_declared_audio_path(
    value: object,
    *,
    source: str,
    workspace: Path,
) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise typer.BadParameter(f"{source} must be a non-empty string")
    resolved = Path(value).expanduser()
    if not resolved.is_absolute():
        resolved = (workspace / resolved).resolve()
    else:
        resolved = resolved.resolve()
    if not resolved.exists():
        raise typer.BadParameter(f"Configured audio file does not exist: {resolved}")
    if resolved.is_dir():
        raise typer.BadParameter(f"Configured audio file is a directory: {resolved}")
    return resolved


def _resolve_audio_file_from_tracks(
    *,
    episode_yaml: dict[str, Any],
    workspace: Path,
) -> Path | None:
    tracks = episode_yaml.get("tracks")
    if not isinstance(tracks, list):
        return None

    preferred, fallback = _collect_track_audio_candidates(
        tracks=tracks,
        base_dir=_resolve_reaper_media_dir(episode_yaml),
        workspace=workspace,
    )

    if len(preferred) == 1:
        return preferred[0]
    if len(preferred) > 1:
        raise typer.BadParameter(
            "Found multiple preferred mix/master/final tracks. Set inputs.transcription_audio to choose one."
            + _legacy_auphonic_input_hint(episode_yaml)
        )
    if len(fallback) == 1:
        return fallback[0]
    if len(fallback) > 1:
        raise typer.BadParameter(
            "Found multiple track audio files and no single preferred mix track. "
            "Set inputs.transcription_audio to choose one (for example a master mix exported for transcription)."
            + _legacy_auphonic_input_hint(episode_yaml)
        )
    return None


def _collect_track_audio_candidates(
    *,
    tracks: list[Any],
    base_dir: Path | None,
    workspace: Path,
) -> tuple[list[Path], list[Path]]:
    preferred: dict[tuple[int, int], Path] = {}
    fallback: dict[tuple[int, int], Path] = {}
    for item in tracks:
        if not isinstance(item, dict):
            continue
        path_raw = item.get("path")
        if not isinstance(path_raw, str) or not path_raw.strip():
            continue
        path = _resolve_track_audio_path(path_raw, base_dir=base_dir, workspace=workspace)
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise typer.BadParameter(f"Track audio file does not exist: {path}") from exc
        except OSError as exc:
            raise typer.BadParameter(f"Cannot inspect track audio file: {path}") from exc
        if stat.S_ISDIR(info.st_mode):
            raise typer.BadParameter(f"Track audio path is a directory: {path}")
        if not stat.S_ISREG(info.st_mode):
            raise typer.BadParameter(f"Track audio path is not a regular file: {path}")

        role = item.get("role")
        is_preferred = isinstance(role, str) and role.strip().lower() in _PREFERRED_AUDIO_TRACK_ROLES
        candidates = preferred if is_preferred else fallback
        candidates.setdefault((info.st_dev, info.st_ino), path)
    return list(preferred.values()), list(fallback.values())


def _resolve_reaper_media_dir(episode_yaml: dict[str, Any]) -> Path | None:
    sources = episode_yaml.get("sources")
    if not isinstance(sources, dict):
        return None
    raw = sources.get("reaper_media_dir")
    if not isinstance(raw, str) or not raw.strip():
        return None
    return Path(raw).expanduser()


def _resolve_track_audio_path(raw: str, *, base_dir: Path | None, workspace: Path) -> Path:
    path = Path(raw).expanduser()
    if path.is_absolute():
        return path.resolve()
    if base_dir is not None:
        return (base_dir / path).resolve()
    return (workspace / path).resolve()


def _import_podcast_transcript_output(
    *,
    cache_dir: Path,
    audio_file: Path,
    transcript_path: Path,
) -> None:
    source = _podcast_transcript_plaintext_path(cache_dir, audio_file)
    transcript_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, transcript_path)


def _uses_podcast_transcript(command: str) -> bool:
    return Path(command).name in _PODCAST_TRANSCRIPT_COMMAND_NAMES


def _podcast_transcript_cache_root(mode_dir: Path) -> Path:
    return mode_dir / _PODCAST_TRANSCRIPT_CACHE_DIRNAME


def _podcast_transcript_cache_dir(*, mode_dir: Path, audio_file: Path) -> Path:
    """Return the episode-local ``TRANSCRIPT_DIR`` for this audio content."""
    return _podcast_transcript_cache_root(mode_dir) / _audio_content_key(audio_file)


def _audio_content_key(audio_file: Path) -> str:
    digest = hashlib.sha256()
    try:
        with audio_file.open("rb") as handle:
            while chunk := handle.read(_HASH_READ_CHUNK_BYTES):
                digest.update(chunk)
    except OSError as exc:
        raise typer.BadParameter(f"Could not read audio file {audio_file}: {exc}") from exc
    return digest.hexdigest()[:_AUDIO_HASH_PREFIX_LENGTH]


def _podcast_transcript_prefix(audio_file: Path) -> str:
    """Readable name podcast-transcript derives from a local audio path (``Audio.prefix``)."""
    stem = audio_file.stem or "episode"
    return stem.encode("utf-8")[:_PODCAST_TRANSCRIPT_PREFIX_MAX_BYTES].decode("utf-8", errors="ignore")


def _podcast_transcript_plaintext_candidates(cache_dir: Path, audio_file: Path) -> tuple[list[Path], list[Path]]:
    """Plain-text outputs podcast-transcript may have written for ``audio_file`` under ``cache_dir``.

    Layout contract: podcast-transcript >= 0.2.0 writes ``<cache_dir>/<prefix>-<12 hex>/<prefix>.txt``
    (see ``_PODCAST_TRANSCRIPT_PREFIX_MAX_BYTES``); older releases wrote ``<cache_dir>/<stem>/<stem>.txt``,
    which is still recognized. Returns ``(current, legacy)`` lists of existing regular files inside real
    (non-symlinked) directories, so neither cleanup nor import ever follows a link out of the cache.
    """
    prefix = unicodedata.normalize("NFC", _podcast_transcript_prefix(audio_file))
    pattern = re.compile(rf"{re.escape(prefix)}-[0-9a-f]{{{_PODCAST_TRANSCRIPT_KEY_HASH_LENGTH}}}")
    current: list[Path] = []
    try:
        entries = sorted(cache_dir.iterdir())
    except FileNotFoundError:
        entries = []
    for entry in entries:
        if not pattern.fullmatch(unicodedata.normalize("NFC", entry.name)) or not _is_real(entry, stat.S_ISDIR):
            continue
        # Build the file name from the entry itself so a decomposed (NFD) directory name still resolves.
        output = entry / f"{entry.name[: -(_PODCAST_TRANSCRIPT_KEY_HASH_LENGTH + 1)]}.txt"
        if _is_real(output, stat.S_ISREG):
            current.append(output)
    legacy_dir = cache_dir / audio_file.stem
    legacy_output = legacy_dir / f"{audio_file.stem}.txt"
    # A dot-segment stem (before Python 3.14, ``...wav`` has stem ``..``) would name a directory outside the cache.
    legacy_valid = audio_file.stem not in {"", ".", ".."}
    is_legacy = legacy_valid and _is_real(legacy_dir, stat.S_ISDIR) and _is_real(legacy_output, stat.S_ISREG)
    return current, [legacy_output] if is_legacy else []


def _is_real(path: Path, kind: Callable[[int], bool]) -> bool:
    """Whether ``path`` itself, not a symlink target, has file type ``kind``; unreadable or overlong is absent."""
    try:
        return kind(path.lstat().st_mode)
    except OSError:
        return False


def _podcast_transcript_plaintext_path(cache_dir: Path, audio_file: Path) -> Path:
    """Return the single plain-text output of this podcast-transcript run.

    Raises ``typer.BadParameter`` naming ``cache_dir`` when there is none or more than one, instead
    of guessing which transcript belongs to this run.
    """
    current, legacy = _podcast_transcript_plaintext_candidates(cache_dir, audio_file)
    # The pre-0.2.0 layout only counts when podcast-transcript wrote no output in the current one.
    candidates = current or legacy
    if not candidates:
        raise typer.BadParameter(
            f"Missing transcript output: podcast-transcript wrote no {_podcast_transcript_prefix(audio_file)}.txt "
            f"under {cache_dir} (expected <name>-<12 hex>/<name>.txt from podcast-transcript >= 0.2.0)"
        )
    if len(candidates) > 1:
        listed = ", ".join(str(path.relative_to(cache_dir)) for path in candidates)
        raise typer.BadParameter(
            f"Ambiguous transcript output: podcast-transcript left several transcripts under {cache_dir}: {listed}"
        )
    return candidates[0]


def _file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def _prune_stale_podcast_transcript_caches(*, keep: Path) -> None:
    """Drop obsolete mode caches after transcription publication has committed."""
    try:
        entries = list(keep.parent.iterdir())
    except OSError as exc:
        typer.echo(
            f"Warning: transcription committed, but could not inspect mode caches at {keep.parent}: {exc}", err=True
        )
        return

    for entry in entries:
        if entry == keep or not _AUDIO_HASH_DIR_PATTERN.fullmatch(entry.name):
            continue
        try:
            if not entry.is_symlink() and entry.is_dir():
                shutil.rmtree(entry)
        except OSError as exc:
            typer.echo(f"Warning: transcription committed, but could not remove mode cache {entry}: {exc}", err=True)


def _update_episode_inputs(
    *,
    store: EpisodeWorkspaceStore,
    episode_yaml: dict[str, Any],
    mode: str,
    mode_transcript: Path,
    mode_chapters: Path | None,
    default_transcript: Path,
    default_chapters: Path | None,
) -> None:
    with store.update_episode_yaml() as current:
        inputs = current.get("inputs")
        if not isinstance(inputs, dict):
            inputs = {}
        inputs = dict(inputs)

        inputs[f"transcript_{mode}"] = _relpath(mode_transcript, store.layout.root)
        inputs["transcript"] = _relpath(default_transcript, store.layout.root)

        if mode_chapters is not None:
            inputs[f"chapters_{mode}"] = _relpath(mode_chapters, store.layout.root)
            if default_chapters is not None:
                inputs["chapters"] = _relpath(default_chapters, store.layout.root)
        else:
            inputs.pop(f"chapters_{mode}", None)
            inputs.pop("chapters", None)

        current["inputs"] = inputs


def _write_transcribe_provenance(
    *,
    store: EpisodeWorkspaceStore,
    mode: str,
    mode_dir: Path,
    command: str,
    args: list[str],
    default_transcript: Path,
    default_chapters: Path | None,
    episode_yaml: dict[str, Any],
) -> None:
    outputs: dict[str, str] = {
        "mode_dir": _relpath(mode_dir, store.layout.root),
        "mode_transcript": _relpath(mode_dir / "transcript.txt", store.layout.root),
        "default_transcript": _relpath(default_transcript, store.layout.root),
    }
    mode_chapters = mode_dir / "chapters.txt"
    if mode_chapters.exists():
        outputs["mode_chapters"] = _relpath(mode_chapters, store.layout.root)
    if default_chapters is not None:
        outputs["default_chapters"] = _relpath(default_chapters, store.layout.root)

    payload: dict[str, object] = {
        "version": 1,
        "mode": mode,
        "command": command,
        "args": list(args),
        "created_at": datetime.now(UTC).isoformat(),
        "outputs": outputs,
    }
    if episode_yaml.get("transcription") and _uses_podcast_transcript(command):
        options = _transcription_options(args)
        if options:
            payload["transcription"] = options
    episode_id = episode_yaml.get("episode_id")
    if isinstance(episode_id, str) and episode_id.strip():
        payload["episode_id"] = episode_id

    sources = episode_yaml.get("sources")
    if isinstance(sources, dict):
        payload["sources"] = sources
    tracks = episode_yaml.get("tracks")
    if isinstance(tracks, list):
        payload["tracks"] = tracks

    provenance_path = mode_dir / "provenance.json"
    atomic_write_text(provenance_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _relpath(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()
