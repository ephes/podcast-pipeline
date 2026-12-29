"""Take the ZIP of a podcast recorder session into a workspace."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import typer

from podcast_pipeline.auphonic_payload import AuphonicConfigError, configured_input_files
from podcast_pipeline.entrypoints.ingest import (
    _TRACK_ID_RE,
    _ensure_track_prefix,
    _printable,
    _sanitize_track_id,
    _unique_track_id,
)
from podcast_pipeline.recorder_zip import (
    SAMPLE_RATE,
    AudioGap,
    RecorderExport,
    RecorderFile,
    RecorderZipError,
    check_free_space,
    open_recorder_zip,
    unpack,
)
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore, WorkspaceStoreError, exclusive_lock

_RECORDER_DIR = "recorder"
_SHOWN_GAPS = 10  # per track; recording.md lists all
_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"})


@dataclass(frozen=True)
class _Plan:
    tracks: list[dict[str, Any]]
    sources: dict[str, Any]
    current: bool  # episode.yaml already describes this very export
    notes: list[str]
    upload_problem: str | None = None  # why `podcast produce` would not upload these tracks


def run_recorder_ingest(
    *, workspace: Path, recorder_zip: Path, replace_tracks: bool = False, dry_run: bool = False
) -> None:
    store = EpisodeWorkspaceStore(workspace)
    if not store.layout.episode_yaml.exists():
        raise typer.BadParameter(f"episode.yaml not found in {workspace}")
    try:
        with open_recorder_zip(recorder_zip.expanduser()) as export:
            _ingest(store, export, replace_tracks=replace_tracks, dry_run=dry_run)
    except (RecorderZipError, WorkspaceStoreError) as exc:
        raise typer.BadParameter(_printable(exc)) from exc
    except OSError as exc:
        raise typer.BadParameter(f"Could not take in the recorder ZIP: {_printable(exc)}") from exc


def _ingest(store: EpisodeWorkspaceStore, export: RecorderExport, *, replace_tracks: bool, dry_run: bool) -> None:
    root = store.layout.root
    recorder_dir = f"{_RECORDER_DIR}/{export.dir_name}"
    target = root / recorder_dir
    plan = _plan(store.read_episode_yaml(), export, root, recorder_dir, replace=replace_tracks)
    typer.echo(f"Workspace: {_printable(root)}")

    if dry_run:
        needed = export.size_of(export.missing_from(target))
        check_free_space(needed, target.parent if target.parent.exists() else root)
        _print_result(export, plan, recorder_dir)
        typer.echo("Dry run: nothing was written.")
        return

    # Shared with `podcast produce`, which reads the tracks while it uploads them.
    busy = WorkspaceStoreError(f"An Auphonic production or another recorder ingest is running for {root}")
    with exclusive_lock(store.layout.auphonic_dir / ".produce.lock", busy=busy):
        changed = export.changed_in(target)
        if missing := export.missing_from(target):
            typer.echo(f"Unpacking {export.size_of(missing) / 1e6:,.0f} MB ...")
            unpack(export, target, missing, notes=_recording_notes(export, plan))
        previous_dir = None
        if not plan.current:
            # The tracks change here and nowhere else, after all files are in place.
            with store.update_episode_yaml() as episode_yaml:
                plan = _plan(episode_yaml, export, root, recorder_dir, replace=replace_tracks)
                previous_dir = _sources(episode_yaml).get("recorder_dir")
                episode_yaml["sources"] = plan.sources
                episode_yaml["tracks"] = plan.tracks
        _print_result(export, plan, recorder_dir)
        for name, other in changed.items():
            swapped = f" (it has the audio of {other}; were the files swapped?)" if other else ""
            typer.echo(f"Changed since it was unpacked, left as it is: {name}{swapped}")
        if plan.current:
            typer.echo("episode.yaml is unchanged." + (" Missing files were unpacked again." if missing else ""))
        elif isinstance(previous_dir, str) and previous_dir != recorder_dir and (root / previous_dir).is_dir():
            # People may have cut its files or use them elsewhere, so only they can decide to delete them.
            typer.echo(
                _printable(f"The previous recording stays in {previous_dir}. Delete it if you no longer need it.")
            )
    if not plan.current:
        _warn_stored_production(store, plan)


def _sources(episode_yaml: Mapping[str, Any]) -> dict[str, Any]:
    sources = episode_yaml.get("sources")
    return dict(sources) if isinstance(sources, dict) else {}


def _plan(data: Mapping[str, Any], export: RecorderExport, root: Path, recorder_dir: str, *, replace: bool) -> _Plan:
    saved: list[dict[str, Any]] = data.get("tracks") or []
    sources = _sources(data)
    same_session = sources.get("recorder_session_id") == export.manifest.session_id
    from_recorder = any(track.get("recorder_take_id") for track in saved)
    if not replace:
        _check_replaceable(saved, sources, from_recorder=from_recorder, same_session=same_session)
        if from_recorder and sources.get("recorder_dir") == recorder_dir:
            return _Plan(tracks=saved, sources=sources, current=True, notes=[])

    takes = {file.track.take_id for file in export.files}
    updated = {
        track["recorder_take_id"]: track for track in saved if same_session and track.get("recorder_take_id") in takes
    }
    kept = [] if replace else [track for track in saved if not track.get("recorder_take_id")]
    tracks = [*_updated_tracks(export, recorder_dir, updated=updated, kept=kept), *kept]
    notes = [f"Kept: {track['track_id']}  {track['path']}" for track in kept]
    notes += [
        f"Removed: {track['track_id']}  {track['path']}"
        for track in saved
        if track not in kept and track not in updated.values()
    ]
    # Track paths would be relative to the Reaper folder; these belong to the workspace.
    sources = {key: value for key, value in sources.items() if key not in ("reaper_media_dir", "tracks_glob")}
    sources |= {"recorder_session_id": export.manifest.session_id, "recorder_dir": recorder_dir}
    problem = _upload_problem({**data, "tracks": tracks, "sources": sources}, root)
    if problem is not None:
        notes.append(f"Note: {problem}")
    return _Plan(tracks=tracks, sources=sources, current=False, notes=notes, upload_problem=problem)


def _upload_problem(episode_yaml: Mapping[str, Any], root: Path) -> str | None:
    """Why `podcast produce` would not upload the recorder tracks of ``episode_yaml``, or None if it would."""
    try:
        files, setting = configured_input_files(episode_yaml=episode_yaml, workspace=root)
    except AuphonicConfigError as exc:
        return f"`podcast produce` cannot upload these tracks yet: {exc}"
    if setting is None:
        return None
    wanted = {
        str((root / track["path"]).resolve()) for track in episode_yaml["tracks"] if track.get("recorder_take_id")
    }
    if wanted <= set(files):
        return None
    return f"`podcast produce` uploads the files from {setting}, not these tracks: {', '.join(files)}"


def _check_replaceable(
    saved: list[dict[str, Any]], sources: Mapping[str, Any], *, from_recorder: bool, same_session: bool
) -> None:
    if from_recorder and not same_session:
        raise RecorderZipError(
            "The workspace holds the tracks of another recorder session. Use a workspace of its own for this "
            "recording, or pass --replace-tracks to replace them."
        )
    if sources.get("reaper_media_dir") or (saved and not from_recorder):
        raise RecorderZipError(
            "The tracks in episode.yaml come from somewhere else, for example from a Reaper folder. "
            "Pass --replace-tracks to replace them with the tracks of the recorder ZIP."
        )


def _updated_tracks(
    export: RecorderExport, recorder_dir: str, *, updated: Mapping[str, dict[str, Any]], kept: list[dict[str, Any]]
) -> Iterator[dict[str, Any]]:
    """The tracks of the export; what people changed in ``updated`` stays."""
    # Every ID that stays is taken before the first new one is chosen.
    used_ids = {track["track_id"] for track in (*updated.values(), *kept)}
    for file, label, track_id in _new_names(export):
        take_id = file.track.take_id
        track = dict(updated.get(take_id) or {"track_id": _unique_track_id(track_id, used_ids)})
        if not track.get("label"):
            track["label"] = label
        yield track | {"path": f"{recorder_dir}/{file.entry.filename}", "recorder_take_id": take_id}


def _new_names(export: RecorderExport) -> Iterator[tuple[RecorderFile, str, str]]:
    """Label and wanted track ID per track; further takes of one name are recognizable by both."""
    seen: Counter[str] = Counter()
    for file in export.files:
        name = file.track.name
        ascii_name = unicodedata.normalize("NFKD", name.translate(_UMLAUTS)).encode("ascii", "ignore").decode()
        track_id = _ensure_track_prefix(_sanitize_track_id(ascii_name))
        assert _TRACK_ID_RE.fullmatch(track_id)
        seen[name.casefold()] += 1
        number = seen[name.casefold()]
        if number > 1:
            name, track_id = f"{name} (take {number})", f"{track_id}_take_{number}"
        yield file, name, track_id


def _warn_stored_production(store: EpisodeWorkspaceStore, plan: _Plan) -> None:
    with suppress(FileNotFoundError, WorkspaceStoreError):  # The tracks are in; `produce` reports a broken state.json.
        if store.read_state().auphonic_production_uuid is not None:
            advice = (
                "`podcast produce --restart` starts a new (paid) one with these."
                if plan.upload_problem is None
                else "Do not restart it yet: a new (paid) production would not get these tracks, see the note above. "
                "`podcast produce --dry-run` shows what it would get."
            )
            typer.echo(f"Note: the stored Auphonic production still has the previous tracks. {advice}")


# --- what people read ------------------------------------------------------------


def _print_result(export: RecorderExport, plan: _Plan, recorder_dir: str) -> None:
    by_take = {track["recorder_take_id"]: track for track in plan.tracks if track.get("recorder_take_id")}
    typer.echo(f"Tracks: {len(export.files)}")
    for file in export.files:
        track = by_take.get(file.track.take_id)
        name = _printable(f"{track['track_id']}  {track.get('label')}" if track else f"(not used)  {file.track.name}")
        typer.echo(f"  {name}, {_clock(file.frames)}, {recorder_dir}/{file.entry.filename}")
    for line in _findings(export, plan, limit=_SHOWN_GAPS):
        typer.echo(_printable(line))
    for note in plan.notes:
        typer.echo(_printable(note))
    typer.echo(f"Details: {recorder_dir}/recording.md and manifest.json")


def _labels(export: RecorderExport, plan: _Plan) -> dict[str, str]:
    """A distinct name per take, as people know it from episode.yaml."""
    counts = Counter(track.get("label") for track in plan.tracks)
    labels = {file.track.take_id: f"{label} (not used)" for file, label, _ in _new_names(export)}
    for track in plan.tracks:
        if (take_id := track.get("recorder_take_id")) in labels and (label := track.get("label")):
            labels[take_id] = label if counts[label] == 1 else f"{label} ({track['track_id']})"
    return labels


def _findings(export: RecorderExport, plan: _Plan, *, limit: int | None = None) -> Iterator[str]:
    """Everything about the recording a producer should know before the edit, one line each."""
    names = Counter(file.track.name.casefold() for file in export.files)
    labels = _labels(export, plan)
    for key, count in names.items():
        if count > 1:
            files = [file for file in export.files if file.track.name.casefold() == key]
            yield (
                f"Several takes: {files[0].track.name} has {count} tracks, probably one person with a new link. "
                "Auphonic treats every track as a speaker of its own and shows its track_id as the name."
            )
    gaps = [line for file in export.files for line in _gap_findings(file, labels[file.track.take_id], limit)]
    yield from gaps or ["Gaps: none reported"]
    for file in export.files:
        for silence in file.track.omitted_silence:
            yield (
                f"Omitted silence: {labels[file.track.take_id]} from {_clock(silence.export_frame)} on was recorded "
                f"{_duration(silence.duration_nanos)} later than the file says"
            )
    for take in export.manifest.empty_takes:
        other = " (there is another track with this name)" if names[take.name.casefold()] else ""
        yield f"No audio: {take.name} joined without recording anything{other}"


def _gap_findings(file: RecorderFile, label: str, limit: int | None) -> Iterator[str]:
    gaps = file.track.audio_gaps
    for gap in gaps[:limit]:
        yield f"Gap: {label} at {_gap_text(file, gap)}"
    if hidden := len(gaps) - len(gaps[:limit]):
        yield f"Gaps: {label} has {hidden} more, see recording.md"
    if omitted := file.track.audio_gaps_omitted:
        yield f"Gaps: {label} has {omitted} more, shorter ones that the recorder did not list"


def _gap_text(file: RecorderFile, gap: AudioGap) -> str:
    place = "an unknown place" if gap.export_frame is None else _clock(gap.export_frame)
    text = f"{place}: up to {_seconds(gap.estimated_loss_frames * 1_000_000_000 // SAMPLE_RATE)} of sound missing, "
    if gap.filled_frames:
        return text + f"filled with {_seconds(gap.filled_frames * 1_000_000_000 // SAMPLE_RATE)} of silence"
    text += "not filled with silence"
    silence, distance = file.track.silence_before(gap)
    if silence:
        text += (
            f" by the recorder; the export inserted about {_seconds(silence)} of silence "
            f"{_seconds(distance * 1_000_000_000 // SAMPLE_RATE)} before this place, "
            "for this gap or for another break such as a reloaded page"
        )
    return text


def _recording_notes(export: RecorderExport, plan: _Plan) -> str:
    labels = _labels(export, plan)
    lines = [
        "# Recording",
        "",
        f"Session {_markdown(export.manifest.session_id)}. All files start at the same moment, "
        "so a time below is the time in the WAV and in the project alike.",
        "",
        "## Tracks",
        "",
    ]
    lines += [
        f"- {_markdown(labels[file.track.take_id])}: {_clock(file.frames)}, `{file.entry.filename}`"
        for file in export.files
    ]
    lines += ["", "## Gaps and other findings", ""]
    lines += [f"- {_markdown(line)}" for line in _findings(export, plan)]
    return "\n".join(lines) + "\n"


def _markdown(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>#|])", r"\\\1", _printable(text))


def _clock(frames: int) -> str:
    millis = frames * 1000 // SAMPLE_RATE
    return f"{millis // 3_600_000}:{millis // 60_000 % 60:02d}:{millis // 1000 % 60:02d}.{millis % 1000:03d}"


def _seconds(nanos: int) -> str:
    return f"{nanos / 1e9:.3f} s"


def _duration(nanos: int) -> str:
    return _clock(nanos * SAMPLE_RATE // 1_000_000_000)
