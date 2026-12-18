"""Offline inventory and conditional relocation plan. No filesystem mutations."""

import os
import re
from collections import Counter, defaultdict
from pathlib import Path, PureWindowsPath
from typing import Any

from .rpp import media_path, scoped

MEDIA = {
    ".flac",
    ".wav",
    ".aif",
    ".aiff",
    ".mp3",
    ".m4a",
    ".ogg",
    ".opus",
    ".mp4",
    ".m4v",
    ".wma",
    ".mov",
    ".wv",
    ".mid",
}
DISCARDED = {68, 69, 70, 71}
ARCHIVE = Path("_verworfen")
ORIGINAL = "_original-ungeschnitten.rpp"
EPISODE = re.compile(r"(?:pp[_-]?|python[-_]podcast[-_](?:episode)?)(\d+)(?=[._-]|$)", re.I)


def episode(path: Path) -> int | None:
    match = EPISODE.match(path.name)
    return int(match[1]) if match else None


def _group(path: Path) -> Path:
    # Keep archived IDs visible on subsequent audits.
    return Path(*path.parts[:2]) if path.is_relative_to(ARCHIVE) else Path(path.parts[0])


def _base(number: int) -> Path:
    folder = Path(f"pp_{number:02d}")
    return ARCHIVE / folder if number in DISCARDED else folder


def _scan_error(error: OSError) -> None:
    raise error


def _inventory(root: Path) -> dict[Path, int]:
    files: dict[Path, int] = {}
    for directory, folders, names in os.walk(root, onerror=_scan_error):
        for name in sorted(folders + names):
            path = Path(directory) / name
            if path.is_symlink():
                raise ValueError(f"Check symlink before planning: {path}")
            files[path.relative_to(root)] = 0 if name in folders else path.stat().st_size
    return dict(sorted(files.items()))


def _references(path: Path) -> dict[tuple[str, str], list[int]]:
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    result: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, scope, key in scoped(lines):
        bay = "PROJBAY" in scope
        if key == "FILE" or (bay and key == "ITEM" and lines[index].split()[1:2] == ["1"]):
            raw = media_path(lines[index])
            if raw:
                result["PROJBAY" if bay else key, raw].append(index + 1)
    return result


def _feed(recorded: set[int]) -> list[dict[str, Any]]:
    # Owner's dated snapshot, not inferred from the number of RSS items.
    missing = {2, 16, 36, 73, *DISCARDED}
    variants = {2: "pp-02.mp3 (PP02 - Django)", 35: "python_podcast_35.mp3 (Python 3.10)"}
    rows = []
    for n in sorted(set(range(1, 74)) | recorded):
        count = None if n > 73 else 0 if n in missing else 2 if n == 42 else 1
        rows.append(
            dict(
                episode=n,
                recorded=n in recorded,
                discarded=n in DISCARDED,
                feed_count=count,
                other_filename=variants.get(n),
            )
        )
    return rows


def _questions(
    top: Path, number: int | None, projects: list[Path], groups: Counter[int], protected: set[Path]
) -> list[str]:
    if top.is_relative_to(ARCHIVE):
        return ["Archivbestand – nicht erneut verschieben"]
    if top.name.casefold() == "pp_73":
        return ["Geschützt – unverändert lassen"]
    if number is None:
        return ["Keiner Aufnahme eindeutig zugeordnet – Test, Fremdprojekt oder Archiv?"]
    result = []
    if groups[number] > 1 or len(projects) != 1:
        result.append("Kein eindeutiges Hauptprojekt – welche Fassung behalten?")
    if top in protected:
        result.append("Referenz aus pp_73 – Originalpfad muss erhalten bleiben")
    if any(episode(project) not in {None, number} for project in projects):
        result.append("Abweichende Aufnahme-ID im Unterordner")
    if re.search("test|misslungen|after_delete", top.name, re.I):
        result.append("Test oder Restbestand?")
    return result


def _destination(path: Path, number: int, project: Path, media: set[Path]) -> Path:
    base = _base(number)
    if path == project:
        return base / (base.name + ".RPP")
    if path.name.lower().endswith(ORIGINAL):
        return base / (base.name + "_original-ungeschnitten.RPP")
    if path.suffix.lower() == ".rpp-bak":
        return Path("_aufraeumen") / path
    if path in media:
        return base / "Recordings" / path.name
    return base / path.relative_to(path.parts[0])


def _conflict(root: Path, top: Path, base: Path, proposed: dict[Path, Path]) -> bool:
    if top != base and (root / base).exists() and not (root / base).samefile(root / top):
        return True
    for target in proposed.values():
        if (root / target).is_dir() or (target.parts[0] == "_aufraeumen" and (root / target).exists()):
            return True
        if any((root / parent).exists() and not (root / parent).is_dir() for parent in target.parents):
            return True
    return False


def _plan(
    root: Path, entries: list[dict[str, Any]], children: dict[Path, list[Path]], media: set[Path], protected: set[Path]
) -> dict[Path, Path]:
    moves: dict[Path, Path] = {}
    groups = Counter(row["episode"] for row in entries if row["episode"] is not None and row["projects"])
    for row in entries:
        top = Path(row["path"])
        n = row["episode"]
        projects = [Path(p) for p in row["projects"] if not p.lower().endswith(ORIGINAL)]
        issues = row["questions"] = _questions(top, n, projects, groups, protected)
        if n is None:
            continue
        base = _base(n)
        row["candidate_project"] = str(base / f"{base.name}.RPP")
        if issues:
            continue
        proposed = {p: _destination(p, n, projects[0], media) for p in children[top]}
        targets = {str(p).casefold() for p in proposed.values()}
        if len(targets) != len(proposed) or _conflict(root, top, base, proposed):
            issues.append("Zielkonflikt – nicht zusammenführen")
            continue
        moves.update({p: q for p, q in proposed.items() if p != q})
    return moves


def _resolve(root: Path, project: Path, raw: str) -> tuple[Path, bool, bool, bool]:
    """Return target, local, missing and whether the parent of backup/ supplied the media."""
    if PureWindowsPath(raw).is_absolute() and not Path(raw).is_absolute():
        return Path(raw), False, True, False
    path = Path(raw.replace("\\", "/"))
    target = (root / project.parent / path).resolve()
    backup_base = (
        project.parent.name.lower() == "backup"
        and not target.exists()
        and not path.is_absolute()
        and (root / project.parent.parent / path).is_file()
    )
    if backup_base:
        target = (root / project.parent.parent / path).resolve()
    local = target.is_relative_to(root)
    return (target.relative_to(root) if local else target, local, not target.is_file(), backup_base)


def _dependencies(
    root: Path, projects: list[Path], media: set[Path]
) -> tuple[list[dict[str, Any]], set[Path], set[Path]]:
    refs: list[dict[str, Any]] = []
    used: set[Path] = set()
    protected = {Path("pp_73")}
    media_by_id = {(root / p).stat().st_ino: p for p in media}
    for project in projects:
        try:
            references = _references(root / project)
        except ValueError as exc:
            raise ValueError(f"Cannot audit {project}: {exc}") from exc
        for (kind, raw), lines in references.items():
            relative, local, missing, backup_base = _resolve(root, project, raw)
            if local and relative not in media and not missing:
                relative = media_by_id.get((root / relative).stat().st_ino, relative)
            if local:
                used.add(relative)
            if project.parts[0].casefold() == "pp_73" and local and relative.parts:
                protected.add(_group(relative))
            refs.append(
                dict(
                    project=str(project),
                    kind=kind,
                    path=raw,
                    lines=lines,
                    target=str(relative),
                    backup_parent=backup_base,
                    missing=missing,
                    external=not local,
                    cross_folder=not relative.is_relative_to(project.parent) or not local,
                )
            )
    return refs, used, protected


def audit(root: Path) -> dict[str, Any]:
    root = root.resolve(strict=True)
    files = _inventory(root)
    children: dict[Path, list[Path]] = defaultdict(list)
    media: set[Path] = set()
    for path in files:
        group = children[_group(path)]
        if (root / path).is_file():
            group.append(path)
            if path.suffix.lower() in MEDIA:
                media.add(path)
    entries: list[dict[str, Any]] = []
    for top, paths in children.items():
        entries.append(
            dict(
                path=str(top),
                episode=episode(top),
                discarded=episode(top) in DISCARDED,
                bytes=sum(files[p] for p in paths),
                projects=[str(p) for p in paths if p.suffix.lower() == ".rpp"],
                backups=[str(p) for p in paths if p.suffix.lower() == ".rpp-bak"],
                media=[str(p) for p in paths if p in media],
            )
        )
    projects = [p for paths in children.values() for p in paths if p.suffix.lower() in {".rpp", ".rpp-bak"}]
    refs, used, protected = _dependencies(root, projects, media)
    used_ids = {(root / p).stat().st_ino for p in used if not p.is_absolute() and (root / p).is_file()}
    loose = sorted(p for p in media - used if len(p.parts) == 1 and (root / p).stat().st_ino not in used_ids)
    possible = {PureWindowsPath(ref["path"]).name.casefold() for ref in refs if ref["missing"]}
    check = [p for p in loose if p.name.casefold() in possible]
    sources = media & used
    moves = _plan(root, entries, children, sources, protected)
    moves.update({p: Path("_aufraeumen") / p for p in loose if p not in check and Path("_aufraeumen") not in children})
    _patches(root, entries, refs, moves)
    recorded = {e["episode"] for e in entries if e["episode"] and (e["media"] or e["projects"])}
    return dict(
        entries=entries,
        files={str(p): size for p, size in files.items()},
        references=refs,
        possible_missing_matches=list(map(str, check)),
        unreferenced_loose=list(map(str, loose)),
        conditional_moves={str(k): str(v) for k, v in moves.items()},
        feed_as_of="2026-12-18",
        episodes=_feed(recorded),
    )


def _replacement(root: Path, ref: dict[str, Any], moves: dict[Path, Path]) -> str | None:
    project, target = Path(ref["project"]), Path(ref["target"])
    if project.parts[0].casefold() == "pp_73":
        return None
    raw = Path(ref["path"])
    if ref["external"]:
        if raw.is_absolute() or PureWindowsPath(raw).is_absolute() or project not in moves:
            return None
        return str(target)
    if ref["kind"] == "PROJBAY" and raw.is_absolute():
        # REAPER stores absolute paths here, even for files in the same project.
        return str(root / moves[target]) if target in moves else None
    if project not in moves and target not in moves and not ref["backup_parent"]:
        if ref["kind"] == "PROJBAY" or not target.is_relative_to(project.parent):
            return None
    return os.path.relpath(moves.get(target, target), moves.get(project, project).parent)


def _patches(root: Path, entries: list[dict[str, Any]], refs: list[dict[str, Any]], moves: dict[Path, Path]) -> None:
    rows = {e["path"]: e for e in entries}
    for ref in refs:
        row = rows[str(_group(Path(ref["project"])))]
        if ref["missing"]:
            warning = "Fehlende Medien zuerst klären"
            if warning not in row["questions"]:
                row["questions"].append(warning)
        patch = _replacement(root, ref, moves)
        if patch is not None and patch != ref["path"]:
            ref["replace_with"] = patch
