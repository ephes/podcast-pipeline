"""``podcast transcript-check``: correct misheard names and terms in a finished transcript."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

import httpx
import typer

from podcast_pipeline.agent_cli_config import AgentCliConfigError
from podcast_pipeline.cli_process import AgentRunnerError
from podcast_pipeline.drafter_runner import workspace_drafter
from podcast_pipeline.transcript_check import Checked, TranscriptCheckError, check_transcript, voxhelm_scorer
from podcast_pipeline.workspace_store import atomic_write_text


def run_transcript_check(
    *, transcript: Path, audio: Path, notes: Path | None, output: Path | None, workspace: Path, force: bool
) -> None:
    base, token = os.environ.get("VOXHELM_API_BASE", "").strip(), os.environ.get("VOXHELM_API_KEY", "").strip()
    if not base or not token:
        raise typer.BadParameter("Set VOXHELM_API_BASE and VOXHELM_API_KEY.")
    if not base.startswith(("http://", "https://")) or not token.isascii():
        raise typer.BadParameter("VOXHELM_API_BASE must start with https:// and VOXHELM_API_KEY must be plain ASCII.")
    target = output or transcript.with_name(f"{transcript.stem}.checked.vtt")
    report = target.with_name(f"{target.stem}.proposals.json")
    if target.resolve() == transcript.resolve():
        raise typer.BadParameter("--output must be another file than the transcript.")
    if not target.parent.is_dir():
        raise typer.BadParameter(f"The folder {target.parent} does not exist.")
    for path in (target, report):
        if path.exists() and not force:
            raise typer.BadParameter(
                f"{path} exists already and may have corrections by hand. Use --force to replace it."
            )
    try:
        with httpx.Client(
            base_url=base.rstrip("/") + "/", headers={"Authorization": f"Bearer {token}"}, timeout=600
        ) as client:
            text, checked = check_transcript(
                transcript,
                audio,
                _text(notes) if notes else "",
                runner=workspace_drafter(workspace),
                scorer=voxhelm_scorer(client),
                progress=typer.echo,
            )
    except (TranscriptCheckError, AgentRunnerError, AgentCliConfigError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    atomic_write_text(target, text)
    atomic_write_text(report, json.dumps([_row(item) for item in checked], ensure_ascii=False, indent=1))
    for item in checked:
        if item.used:
            typer.echo(f"  {_clock(item.correction.cue.start)}  {item.correction.old} -> {item.correction.new}")
    used = sum(item.used for item in checked)
    typer.echo(f"{used} of {len(checked)} proposals used: {target}")
    typer.echo(f"All proposals with their scores: {report}")


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise TranscriptCheckError(f"{path} is not UTF-8 text.") from exc


def _row(item: Checked) -> dict[str, object]:
    return {
        "time": _clock(item.correction.cue.start),
        "old": item.correction.old,
        "new": item.correction.new,
        "score": round(item.score, 2) if math.isfinite(item.score) else None,
        "in_notes": item.correction.from_notes,
        "used": item.used,
    }


def _clock(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600:02d}:{whole // 60 % 60:02d}:{whole % 60:02d}"
