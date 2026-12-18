"""Plan edits on the source timeline and publish only one playable project."""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from podcast_pipeline.workspace_store import atomic_write_text
from podcast_pipeline.yaml_inputs import UniqueKeySafeLoader

from . import audio
from .rpp import Item, Project

Time = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Label = Annotated[str, Field(min_length=1)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Chapter(StrictModel):
    start: Time
    title: Label


class Interval(StrictModel):
    start: Time
    end: Time
    reason: Label


class Cut(Interval):
    fixed: bool | Literal["start", "end"] = False


class Pause(Interval):
    keep: Time = 1.2


class Plan(StrictModel):
    cuts: list[Cut] = []
    pauses: list[Pause] = []
    candidates: list[Interval] = []
    chapters: list[Chapter] = []


class Removal(Interval):
    kind: Literal["cut", "pause"]


def _validate(spans: Sequence[Interval], duration: float) -> None:
    previous = 0.0
    for span in sorted(spans, key=lambda s: s.start):
        if not previous <= span.start < span.end <= duration:
            raise ValueError(f"Invalid, overlapping or out-of-project interval: {span.reason}")
        previous = span.end


def _removals(plan: Plan, items: list[Item], duration: float) -> list[Removal]:
    _validate([*plan.cuts, *plan.pauses, *plan.candidates], duration)
    if any(ch.start > duration for ch in plan.chapters):
        raise ValueError("Chapter after project end")
    result = []
    for pause in plan.pauses:
        half = pause.keep / 2
        result.append(Removal(start=pause.start + half, end=pause.end - half, reason=pause.reason, kind="pause"))
    for cut in plan.cuts:
        a = cut.start if cut.fixed in (True, "start") else audio.snap(items, cut.start, duration)
        b = cut.end if cut.fixed in (True, "end") else audio.snap(items, cut.end, duration)
        result.append(Removal(start=a, end=b, reason=cut.reason, kind="cut"))
    _validate([*result, *plan.candidates], duration)
    return sorted(result, key=lambda r: r.start)


def _time(t: float, removed: list[Removal]) -> float:
    return t - sum(max(0.0, min(t, r.end) - r.start) for r in removed)


def _pieces(items: list[Item], keeps: list[tuple[float, float]]) -> list[Item]:
    pieces = []
    pos = 0.0
    for start, end in keeps:
        for item in items:
            a, b = max(item.start, start), min(item.end, end)
            if a < b:
                pieces.append(item.segment(a, b, start - pos))
        pos += end - start
    if not pieces:
        raise ValueError("No audio remains")
    return pieces


def _report(
    events: Sequence[Interval],
    removed: list[Removal],
    duration: float,
    pad: float,
) -> tuple[list[dict[str, object]], list[tuple[float, float]]]:
    rows = []
    clips = []
    pos = 0.0
    for event in events:
        a, b = _time(event.start, removed), _time(event.end, removed)
        start, end = max(0.0, a - pad), min(duration, b + pad)
        rows.append(dict(**event.model_dump(), new_start=a, new_end=b, mp3=pos + 0.5 + a - start))
        clips.append((start, end))
        pos += 0.5 + end - start
    return rows, clips


def _markdown(
    before: float, after: float, changes: list[dict[str, object]], candidates: list[dict[str, object]]
) -> str:
    lines = ["# Vorschnitt", f"\n{before:.3f} s → {after:.3f} s\n"]
    for title, rows in [("Schnitte", changes), ("Kandidaten", candidates)]:
        lines.extend(
            [f"## {title}\n", "| # | Typ | Original (s) | Neu (s) | MP3 (s) | Grund |", "|---|---|---|---|---|---|"]
        )
        for n, r in enumerate(rows, 1):
            reason = " ".join(str(r["reason"]).split()).replace("|", "\\|")
            lines.append(
                f"| {n} | {r.get('kind', '?')} | {r['start']:.3f}–{r['end']:.3f} | "
                f"{r['new_start']:.3f} | {r['mp3']:.3f} | {reason} |"
            )
        lines.append("")
    return "\n".join(lines)


def _closed(project: Path) -> None:
    names = {project.name.lower() + ext for ext in (".lock", ".lck")}
    names.update({project.stem.lower() + ".lock", "." + project.name.lower() + ".lock"})
    if any(p.name.lower() in names for p in project.parent.iterdir()):
        raise ValueError("REAPER project lock present")
    result = subprocess.run(["pgrep", "-ix", "reaper"], capture_output=True)
    if result.returncode != 1 or result.stderr:
        raise ValueError("Close REAPER first; cannot confirm it is stopped")


def _install(project: Path, backup: Path, current: bytes, original: bytes, rendered: str, first: bool) -> None:
    _closed(project)
    if project.read_bytes() != current or project.is_symlink() or backup.is_symlink():
        raise ValueError("Project changed during preview")
    if first:
        # Publish a fully synced copy exclusively. Never hard-link the live RPP itself.
        with NamedTemporaryFile(dir=project.parent) as stage:
            stage.write(original)
            stage.flush()
            os.fsync(stage.fileno())
            os.link(stage.name, backup)
    if backup.read_bytes() != original:
        raise ValueError("Original changed during preview")
    atomic_write_text(project, rendered)


def _publish(
    workspace: Path, pieces: list[Item], clips: dict[str, list[tuple[float, float]]], data: str, markdown: str
) -> None:
    dest = workspace / "precut"
    if dest.is_symlink():
        raise ValueError("Expected regular workspace precut directory")
    dest.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=dest) as tmp:
        for name, windows in clips.items():
            if windows:
                audio.preview(pieces, windows, Path(tmp) / name)
        for name, windows in clips.items():
            if windows:
                (Path(tmp) / name).replace(dest / name)
            else:
                (dest / name).unlink(missing_ok=True)
        atomic_write_text(dest / "vorschnitt.json", data)
        atomic_write_text(dest / "vorschnitt.md", markdown)


def _validate_paths(workspace: Path, project: Path, path: Path, install: bool) -> Path:
    if (
        not path.is_relative_to(workspace)
        or workspace.is_relative_to(project.parent)
        or (project.parent.parent.name == "REAPER Media" and workspace.is_relative_to(project.parent.parent))
        or project.is_relative_to(workspace / "precut")
        or path.is_relative_to(workspace / "precut")
    ):
        raise ValueError("Use a cut list in a separate workspace")
    if install and (not re.fullmatch(r"pp_\d{2,}\.RPP", project.name) or project.parent.name != project.stem):
        raise ValueError("Install requires pp_NN/pp_NN.RPP")
    backup = project.with_name(project.stem + "_original-ungeschnitten.RPP")
    if project.is_symlink() or backup.is_symlink() or project.name.lower().endswith("_original-ungeschnitten.rpp"):
        raise ValueError("Expected regular RPP files")
    return backup


def precut(workspace: Path, project: Path, cuts: Path, *, dry_run: bool = False, install: bool = False) -> str:
    if install and dry_run:
        raise ValueError("--install and --dry-run are mutually exclusive")
    workspace = workspace.resolve(strict=True)
    project = project.parent.resolve(strict=True) / project.name
    path = (workspace / cuts).resolve(strict=True)
    backup = _validate_paths(workspace, project, path, install)
    if install:
        _closed(project)
    current = project.read_bytes()
    first = not backup.exists()
    original = current if first else backup.read_bytes()
    source = Project.parse(project.parent, original.decode("utf-8-sig"))
    if first and any(re.match(r'"?_(SCHNITT|PAUSE) [0-9]', text) for _, _, text in source.markers.values()):
        raise ValueError("Missing original for an already cut project")
    plan = Plan.model_validate(yaml.load(path.read_text(), Loader=UniqueKeySafeLoader))
    if install and not (plan.cuts or plan.pauses):
        raise ValueError("No approved edits")
    before = max(i.end for i in source.items)
    removed = _removals(plan, source.items, before)
    after = _time(before, removed)
    keeps = [
        (a, b)
        for a, b in zip([0.0, *(r.end for r in removed)], [*(r.start for r in removed), before], strict=True)
        if a < b
    ]
    pieces = _pieces(source.items, keeps)
    times = {index: _time(t, removed) for index, (_, t, _) in source.markers.items()}
    extra = [(_time(ch.start, removed), ch.title) for ch in plan.chapters]
    for n, r in enumerate(removed, 1):
        tag = "SCHNITT" if r.kind == "cut" else "PAUSE"
        extra.append((_time(r.start, removed), f"_{tag} {n}: {r.reason}"))
    rendered = source.render(pieces, times, extra)
    changes, joins = _report(removed, removed, after, 6.0)
    candidates, options = _report(plan.candidates, removed, after, 4.0)
    markdown = _markdown(before, after, changes, candidates)
    if not dry_run:
        data = json.dumps(
            dict(before=before, after=after, removes=changes, keeps=keeps, candidates=candidates),
            indent=2,
            ensure_ascii=False,
        )
        _publish(
            workspace, pieces, {"schnitte_vorhoeren.mp3": joins, "kandidaten_vorhoeren.mp3": options}, data, markdown
        )
    if install:
        _install(project, backup, current, original, rendered, first)
    return markdown
