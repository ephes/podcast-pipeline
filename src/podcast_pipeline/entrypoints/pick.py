from __future__ import annotations

import shlex
import shutil
import unicodedata
from pathlib import Path
from uuid import UUID

import typer

from podcast_pipeline.domain.models import Candidate
from podcast_pipeline.pick_core import (
    candidate_generation,
    find_candidate_by_id,
    load_candidates,
    load_workspace,
    save_candidate_selection,
    selection_complete,
)
from podcast_pipeline.terminal_text import terminal_text
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore


def _resume_hint(retry: list[str]) -> str:
    command = shlex.join(retry)
    if terminal_text(command, limit=len(command)) == command:
        return f"Resume with {command}"
    # Escaping would change the quoted path, so a pasted command would target another directory.
    return "Resume by running the same pick command again with --resume."


def run_pick(
    *,
    workspace: Path,
    asset_id: str | None,
    candidate_id: UUID | None,
    resume: bool = False,
) -> None:
    if candidate_id is not None and asset_id is None:
        raise typer.BadParameter("--candidate-id requires --asset-id")
    store = EpisodeWorkspaceStore(workspace)
    layout = store.layout
    try:
        candidates_by_asset = load_candidates(layout=layout, asset_id=asset_id)
    except ValueError as exc:
        raise typer.BadParameter(terminal_text(str(exc))) from exc
    if not candidates_by_asset:
        raise typer.BadParameter(f"No candidates found under {terminal_text(str(layout.copy_candidates_dir))}")

    workspace_state = load_workspace(store)
    assets_by_id = {asset.asset_id: asset for asset in workspace_state.assets}

    typer.echo(f"Workspace: {terminal_text(str(workspace))}")
    completed = 0
    retry = ["podcast", "pick", "--workspace", str(workspace), "--resume"]
    if asset_id is not None:
        retry.extend(["--asset-id", asset_id])
    total = len(candidates_by_asset)
    try:
        for asset_key in sorted(candidates_by_asset):
            if resume:
                with store.publication_lock():
                    if selection_complete(layout, load_workspace(store), asset_key):
                        typer.echo(f"Skipped {terminal_text(asset_key)}: already selected.")
                        completed += 1
                        continue
            candidates = candidates_by_asset[asset_key]
            generations = {c.candidate_id: candidate_generation(layout=layout, candidate=c) for c in candidates}
            existing = assets_by_id.get(asset_key)
            chosen = _choose_candidate(
                asset_id=asset_key,
                candidates=candidates,
                candidate_id=candidate_id,
                selected_candidate_id=existing.selected_candidate_id if existing else None,
            )
            workspace_state = save_candidate_selection(
                store=store,
                workspace=workspace_state,
                candidate=chosen,
                candidates=candidates,
                selected_format=chosen.format,
                selected_text=chosen.content,
                require_unselected=resume,
                expected_generation=generations[chosen.candidate_id],
            )
            assets_by_id = {asset.asset_id: asset for asset in workspace_state.assets}
            selected_path = layout.selected_text_path(asset_key, chosen.format)
            completed += 1
            typer.echo(
                f"Selected {terminal_text(asset_key)}: {terminal_text(str(selected_path))} "
                f"(candidate={chosen.candidate_id})"
            )
    except (KeyboardInterrupt, Exception) as exc:
        typer.echo(f"Pick incomplete: {completed}/{total} assets committed. Earlier receipts remain saved.", err=True)
        if not isinstance(exc, (typer.Abort, KeyboardInterrupt, EOFError)):
            typer.echo(f"Selection stopped: {terminal_text(str(exc))}", err=True)
        typer.echo(_resume_hint(retry), err=True)
        raise typer.Exit(1) from None


def _choose_candidate(
    *,
    asset_id: str,
    candidates: list[Candidate],
    candidate_id: UUID | None,
    selected_candidate_id: UUID | None,
) -> Candidate:
    if candidate_id is not None:
        match = find_candidate_by_id(candidates, candidate_id)
        if match is None:
            raise typer.BadParameter(f"candidate_id {candidate_id} not found for asset {terminal_text(asset_id)}")
        typer.echo(f"Asset: {terminal_text(asset_id)}")
        typer.echo(f"Candidate: {candidate_id}")
        return match

    typer.echo(f"Asset: {terminal_text(asset_id)}")
    if len(candidates) == 1:
        typer.echo("Only one candidate found.")
        return candidates[0]

    default_index = _candidate_index(candidates, selected_candidate_id)
    if selected_candidate_id is not None and default_index is None:
        typer.echo("Previously selected candidate missing; defaulting to 1.", err=True)

    while True:
        for idx, candidate in enumerate(candidates, start=1):
            marker = "*" if candidate.candidate_id == selected_candidate_id else " "
            preview = _candidate_preview(candidate)
            typer.echo(f"{marker} [{idx}] {preview} ({candidate.format.value}) {candidate.candidate_id}")

        answer = typer.prompt("Select candidate (or v N to view)", default=str(default_index or 1))
        number = str(answer).strip()
        view = number.startswith("v ")
        try:
            index = int(number.removeprefix("v "))
        except ValueError:
            index = 0
        if not 1 <= index <= len(candidates):
            typer.echo(f"Enter a number between 1 and {len(candidates)}, or v N to view.", err=True)
            continue
        if not view:
            return candidates[index - 1]
        typer.echo(f"Viewing candidate {index}")
        _view_text(candidates[index - 1].content)


_VIEW_COLUMNS = 80
_VIEW_ROWS = 8


def _is_mark(char: str) -> bool:
    return bool(unicodedata.combining(char)) or unicodedata.category(char) in {"Mn", "Me"}


def _unit_width(unit: str) -> int:
    """Terminal cells of one character and the marks that follow it, as displayed."""
    if _is_mark(unit[0]):
        return 0  # marks without a base character at the start of a line
    shown = terminal_text(unit[0])
    if shown != unit[0]:
        return len(shown)  # an escape is plain ASCII; marks are never escaped
    if unicodedata.east_asian_width(unit[0]) in "WF":
        return 2
    # A variation selector 16 asks for emoji presentation, which terminals draw two cells wide.
    return 2 if "\ufe0f" in unit else 1


def _view_text(text: str) -> None:
    columns = max(20, min(_VIEW_COLUMNS, shutil.get_terminal_size((_VIEW_COLUMNS, 24)).columns))
    offset = 0
    rows = 0
    while offset < len(text):
        # Wrap by displayed width (escapes and wide characters included) and keep
        # physical line breaks, so a page never exceeds _VIEW_ROWS terminal rows.
        # A character and the marks after it are never split across rows.
        row: list[str] = []
        width = 0
        while offset < len(text):
            if text[offset] == "\n":
                offset += 1
                break
            end = offset + 1
            while end < len(text) and _is_mark(text[end]):
                end += 1
            unit = text[offset:end]
            unit_width = _unit_width(unit)
            if row and width + unit_width > columns:
                break
            row.append(terminal_text(unit, limit=10 * len(unit)))
            width += unit_width
            offset = end
        typer.echo("".join(row))
        if offset == len(text):
            return
        rows += 1
        if rows == _VIEW_ROWS:
            rows = 0
            if not typer.confirm("Show next page?", default=False):
                return


def _candidate_index(candidates: list[Candidate], candidate_id: UUID | None) -> int | None:
    if candidate_id is None:
        return None
    for idx, candidate in enumerate(candidates, start=1):
        if candidate.candidate_id == candidate_id:
            return idx
    return None


def _candidate_preview(candidate: Candidate) -> str:
    first_line = _first_non_empty_line(candidate.content)
    cleaned = first_line.lstrip("#").strip() if first_line else ""
    if not cleaned:
        cleaned = "(empty)"
    return terminal_text(cleaned, limit=72)


def _first_non_empty_line(text: str) -> str:
    for line in text[:4096].split("\n"):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""
