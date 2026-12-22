from __future__ import annotations

import errno
import re
import stat
from collections.abc import Iterator
from contextlib import nullcontext
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

import typer

from podcast_pipeline.workspace_store import EpisodeWorkspaceStore, WorkspaceStoreError

_TRACK_ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_TRACK_ID_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_TRACK_PERSON_NUMBER_RE = re.compile(r"^(?P<name>.+?)[\s._-]*[\[(]?(?<!\d)(?P<number>\d{1,3})[\])]?$")
_TRACK_LABEL_CLEAN_RE = re.compile(r"[\s._-]+")


def run_ingest(
    *,
    workspace: Path,
    reaper_media_dir: Path,
    tracks_glob: str,
    dry_run: bool = False,
) -> None:
    if not tracks_glob.strip():
        raise typer.BadParameter("tracks_glob must be non-empty")

    media_dir = reaper_media_dir.expanduser()
    if not media_dir.exists():
        raise typer.BadParameter(f"reaper media dir does not exist: {media_dir}")
    if not media_dir.is_dir():
        raise typer.BadParameter(f"reaper media dir is not a directory: {media_dir}")
    media_dir = media_dir.resolve()

    track_paths = _collect_track_paths(media_dir, tracks_glob)
    if not track_paths:
        raise typer.BadParameter(f"No tracks found in {media_dir} matching {tracks_glob!r}")

    store = EpisodeWorkspaceStore(workspace)
    try:
        context = nullcontext(store.read_episode_yaml()) if dry_run else store.update_episode_yaml()
        with context as episode_yaml:
            saved_tracks = episode_yaml.get("tracks", [])
            tracks, retained = _build_tracks(track_paths, saved_tracks, media_dir)
            if dry_run:
                typer.echo(f"Workspace: {_printable(workspace)}")
                _print_track_changes(saved_tracks, tracks, retained)
                return

            sources = episode_yaml.get("sources")
            if not isinstance(sources, dict):
                sources = {}
            sources = dict(sources)
            sources["reaper_media_dir"] = str(media_dir)
            sources["tracks_glob"] = tracks_glob
            episode_yaml["sources"] = sources
            episode_yaml["tracks"] = tracks
    except FileNotFoundError as exc:
        raise typer.BadParameter(f"episode.yaml not found in {workspace}") from exc
    except WorkspaceStoreError as exc:
        raise typer.BadParameter(str(exc)) from exc

    typer.echo(f"Workspace: {workspace}")
    typer.echo(f"Tracks: {len(episode_yaml['tracks'])}")


def _print_track_changes(
    saved_tracks: list[dict[str, Any]], tracks: list[dict[str, Any]], retained: dict[int, str]
) -> None:
    retained_paths = set(retained.values())
    for track in tracks:
        status = "Retained" if track["path"] in retained_paths else "Added"
        typer.echo(f"{status}: {_printable(track['track_id'])}  {_printable(track['path'])}")
    for index, track in enumerate(saved_tracks):
        if index not in retained:
            typer.echo(f"Removed: {_printable(track['track_id'])}  {_printable(track['path'])}")


def _printable(value: object) -> str:
    # Escape control characters so one track always prints as one line.
    return "".join(char if char.isprintable() and char != "\\" else repr(char)[1:-1] for char in str(value))


def _collect_track_paths(media_dir: Path, tracks_glob: str) -> list[Path]:
    pattern = Path(tracks_glob)
    if pattern.anchor:
        raise typer.BadParameter("tracks_glob must be relative to the media directory")
    if tracks_glob.endswith("/") or not pattern.parts:
        return []  # A directory-only match cannot be a track; a trailing "." is normalized away.

    parts = list(pattern.parts)
    if parts[-1] == "**":
        parts.append("*")
    directories = {media_dir}
    try:
        for part in parts[:-1]:
            if part == "**":
                directories = set(_recursive_directories(directories))
            else:
                directories = {
                    path
                    for parent in directories
                    for path in _matching_children(parent, part)
                    if stat.S_ISDIR(_file_mode(path))
                }
        candidates = {
            path
            for parent in directories
            for path in _matching_children(parent, parts[-1])
            if stat.S_ISREG(_file_mode(path))
        }
    except OSError as exc:
        raise typer.BadParameter(f"Cannot scan Reaper media: {_printable(exc)}") from exc
    return sorted(candidates, key=lambda path: path.as_posix())


def _matching_children(parent: Path, pattern: str) -> Iterator[Path]:
    if not any(char in pattern for char in "*?["):
        yield parent / pattern
        return
    for child in parent.iterdir():
        if fnmatch(child.name, pattern):
            yield child


def _file_mode(path: Path) -> int:
    try:
        return path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return 0
    except OSError as exc:
        if exc.errno == errno.ELOOP:  # A symlink loop cannot point to a track or directory.
            return 0
        raise


def _recursive_directories(roots: set[Path]) -> Iterator[Path]:
    pending = list(roots)
    seen: set[Path] = set()
    while pending:
        parent = pending.pop()
        if parent in seen:
            continue
        seen.add(parent)
        yield parent
        # As with Path.glob, ** itself never descends through a directory symlink.
        pending.extend(child for child in parent.iterdir() if stat.S_ISDIR(child.lstat().st_mode))


def _index_existing_tracks(entries: list[dict[str, Any]], media_dir: Path) -> dict[str, int]:
    media_dir = media_dir.resolve()
    mapping: dict[str, int] = {}
    # Saved paths (also lexically normalized) win over resolved-path keys, so a saved
    # symlink cannot hide the entry of the file it points to.
    for index, entry in enumerate(entries):
        lexical = _lexical_track_path(entry.get("path"), media_dir)
        if lexical is not None:
            mapping.setdefault(lexical, index)
    for index, entry in enumerate(entries):
        raw_path = entry.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        for key in _track_path_keys(raw_path.strip(), media_dir):
            mapping.setdefault(key, index)
    return mapping


def _track_path_keys(raw_path: str, media_dir: Path) -> set[str]:
    keys = {_path_key(raw_path)}
    path_obj = Path(raw_path)
    if path_obj.is_absolute():
        rel = _safe_relative_path(path_obj, media_dir)
        if rel is not None:
            keys.add(rel.as_posix())
    else:
        abs_path = _safe_resolve_path(media_dir / path_obj)
        if abs_path is not None:
            keys.add(abs_path.as_posix())
    return keys


def _safe_relative_path(path: Path, base: Path) -> Path | None:
    try:
        return path.resolve().relative_to(base)
    except (OSError, RuntimeError, ValueError):
        return None


def _safe_resolve_path(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _build_tracks(
    track_paths: list[Path],
    saved_tracks: list[dict[str, Any]],
    media_dir: Path,
) -> tuple[list[dict[str, Any]], dict[int, str]]:
    existing_tracks = _index_existing_tracks(saved_tracks, media_dir)
    retained: dict[int, Path] = {}
    matches: list[tuple[Path, str, dict[str, Any] | None]] = []
    priority: dict[Path, int] = {}
    for path in track_paths:
        rel_path = path.relative_to(media_dir).as_posix()
        abs_key = path.resolve().as_posix()
        index = _find_existing_track(existing_tracks, rel_path, abs_key)
        existing = saved_tracks[index] if index is not None else None
        matches.append((path, rel_path, existing))
        if existing is None or index is None:
            continue
        # 0: saved under this very path; 1: reached without a symlink (media_dir is
        # resolved); 2: a symlink alias that only resolves to the saved file.
        if _lexical_track_path(existing.get("path"), media_dir) == rel_path:
            priority[path] = 0
        else:
            priority[path] = 1 if abs_key == path.as_posix() else 2

        if index not in retained or priority[path] < priority[retained[index]]:
            retained[index] = path

    used_ids: set[str] = set()
    reserved = _reserve_existing_track_ids(matches, priority, used_ids)

    tracks: list[dict[str, Any]] = []
    for path, rel_path, existing in matches:
        track_id = reserved.get(path) or _choose_track_id(existing, path, used_ids)
        tracks.append(_track_entry(existing, track_id, rel_path, path))
    return tracks, {index: path.relative_to(media_dir).as_posix() for index, path in retained.items()}


def _track_entry(existing: dict[str, Any] | None, track_id: str, rel_path: str, path: Path) -> dict[str, Any]:
    track: dict[str, Any] = {"track_id": track_id, "path": rel_path}
    if label := _choose_label(existing, path):
        track["label"] = label
    if role := _choose_role(existing):
        track["role"] = role
    if existing:
        for key, value in existing.items():
            if key in {"track_id", "path", "label", "role"}:
                continue
            track.setdefault(key, value)
    return track


def _lexical_track_path(raw_path: object, media_dir: Path) -> str | None:
    """Return a saved track path relative to the media dir without following symlinks.

    Only ``.`` segments and repeated slashes are collapsed; ``..`` stays, because
    through a symlinked directory it can name a different file.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    saved = PurePosixPath(_path_key(raw_path.strip()))
    if not saved.is_absolute():
        return saved.as_posix()
    try:
        return saved.relative_to(media_dir.as_posix()).as_posix()
    except ValueError:
        return None


def _reserve_existing_track_ids(
    matches: list[tuple[Path, str, dict[str, Any] | None]],
    priority: dict[Path, int],
    used_ids: set[str],
) -> dict[Path, str]:
    # Lower priority values reserve their saved IDs first; ties keep path order.
    reserved: dict[Path, str] = {}
    for rank in (0, 1, 2):
        for path, _rel_path, existing in matches:
            if existing is None or priority.get(path) != rank:
                continue
            raw_id = existing.get("track_id")
            if isinstance(raw_id, str) and _TRACK_ID_RE.fullmatch(raw_id) and raw_id not in used_ids:
                reserved[path] = raw_id
                used_ids.add(raw_id)
    return reserved


def _find_existing_track(
    existing_tracks: dict[str, int],
    rel_key: str,
    abs_key: str,
) -> int | None:
    for key in (rel_key, abs_key, _path_key(rel_key), _path_key(abs_key)):
        existing = existing_tracks.get(key)
        if existing is not None:
            return existing
    return None


def _choose_track_id(
    existing: dict[str, Any] | None,
    path: Path,
    used_ids: set[str],
) -> str:
    candidate = None
    if existing is not None:
        raw = existing.get("track_id")
        if isinstance(raw, str) and raw.strip():
            candidate = raw if _TRACK_ID_RE.fullmatch(raw) else _sanitize_track_id(raw)
    if candidate is None:
        parsed = _parse_person_number(path.stem)
        if parsed is not None:
            name, number = parsed
            base = _sanitize_track_id(name)
            candidate = f"{base}_{number:02d}"
        else:
            candidate = _sanitize_track_id(path.stem)
    candidate = _ensure_track_prefix(candidate)
    return _unique_track_id(candidate, used_ids)


def _choose_label(existing: dict[str, Any] | None, path: Path) -> str | None:
    if existing is not None:
        raw = existing.get("label")
        if isinstance(raw, str) and raw.strip():
            return raw
    parsed = _parse_person_number(path.stem)
    if parsed is not None:
        name, number = parsed
        base = _normalize_label(name)
        if base:
            return f"{base} {number}"
    label = _normalize_label(path.stem)
    return label or None


def _choose_role(existing: dict[str, Any] | None) -> str | None:
    if existing is not None:
        raw = existing.get("role")
        if isinstance(raw, str) and raw.strip():
            return raw
    return None


def _sanitize_track_id(value: str) -> str:
    cleaned = _TRACK_ID_CLEAN_RE.sub("_", value.strip().lower()).strip("_")
    return cleaned or "track"


def _ensure_track_prefix(value: str) -> str:
    if _TRACK_ID_RE.fullmatch(value):
        return value
    if value and value[0].isalpha():
        value = _TRACK_ID_CLEAN_RE.sub("_", value).strip("_")
        if _TRACK_ID_RE.fullmatch(value):
            return value
    return f"track_{value}" if value else "track"


def _unique_track_id(candidate: str, used_ids: set[str]) -> str:
    if candidate not in used_ids:
        used_ids.add(candidate)
        return candidate
    index = 2
    while True:
        deduped = f"{candidate}_{index:02d}"
        if deduped not in used_ids:
            used_ids.add(deduped)
            return deduped
        index += 1


def _path_key(value: str) -> str:
    return value.replace("\\", "/")


def _parse_person_number(stem: str) -> tuple[str, int] | None:
    candidate = stem.strip()
    if not candidate:
        return None
    match = _TRACK_PERSON_NUMBER_RE.match(candidate)
    if not match:
        return None
    name = match.group("name").strip(" _-")
    if not name or not re.search(r"[A-Za-z]", name):
        return None
    number = int(match.group("number"))
    return name, number


def _normalize_label(value: str) -> str:
    return _TRACK_LABEL_CLEAN_RE.sub(" ", value).strip()
