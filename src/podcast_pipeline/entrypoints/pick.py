from __future__ import annotations

import shlex
import shutil
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from uuid import UUID

import typer

from podcast_pipeline.domain.models import Candidate
from podcast_pipeline.pick_core import (
    candidate_generation,
    find_candidate_by_id,
    load_candidates,
    load_workspace,
    matches_transcript,
    save_candidate_selection,
    selection_complete,
    suggested_candidate,
)
from podcast_pipeline.summary_inputs import current_transcript_sha256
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
        raise typer.BadParameter(
            f"No candidates found under {terminal_text(str(layout.copy_candidates_dir))}. Run `podcast draft` first."
        )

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
                transcript_sha256=current_transcript_sha256(layout),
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
    transcript_sha256: str | None,
) -> Candidate:
    if candidate_id is not None:
        match = find_candidate_by_id(candidates, candidate_id)
        if match is None:
            raise typer.BadParameter(f"candidate_id {candidate_id} not found for asset {terminal_text(asset_id)}")
        typer.echo(f"Asset: {terminal_text(asset_id)}")
        typer.echo(f"Candidate: {candidate_id}")
        return match

    typer.echo(f"Asset: {terminal_text(asset_id)}")
    suggested = suggested_candidate(candidates, transcript_sha256)
    if len(candidates) == 1 and suggested is not None:
        typer.echo("Only one candidate found.")
        return candidates[0]

    default_index = _default_index(candidates, selected_candidate_id, suggested)

    while True:
        for idx, candidate in enumerate(candidates, start=1):
            marker = "*" if candidate.candidate_id == selected_candidate_id else " "
            preview = _candidate_preview(candidate)
            earlier = " (earlier transcript)" if matches_transcript(candidate, transcript_sha256) is False else ""
            typer.echo(f"{marker} [{idx}] {preview} ({candidate.format.value}) {candidate.candidate_id}{earlier}")

        answer = typer.prompt(
            "Select candidate (v N to view, d N M to compare)",
            default=str(default_index) if default_index is not None else None,
        )
        try:
            choice = _handle_choice(str(answer), candidates)
        except ValueError:
            typer.echo(f"Enter a number between 1 and {len(candidates)}, v N to view, or d N M to compare.", err=True)
            continue
        if choice is not None:
            return choice


def _default_index(
    candidates: list[Candidate], selected_candidate_id: UUID | None, suggested: Candidate | None
) -> int | None:
    """The present selection, else the suggested candidate; None leaves the choice to the producer."""
    if suggested is None:
        typer.echo("All candidates are from an earlier transcript. Run `podcast draft` for new ones.", err=True)
    selected_index = _candidate_index(candidates, selected_candidate_id)
    if selected_index is not None:
        return selected_index
    index = _candidate_index(candidates, suggested.candidate_id) if suggested is not None else None
    if selected_candidate_id is not None:
        fallback = f"; defaulting to {index}" if index is not None else ""
        typer.echo(f"Previously selected candidate missing{fallback}.", err=True)
    return index


def _handle_choice(answer: str, candidates: list[Candidate]) -> Candidate | None:
    def index(number: str) -> int:
        value = int(number)
        if not 1 <= value <= len(candidates):
            raise ValueError
        return value

    match answer.split():
        case [number]:
            return candidates[index(number) - 1]
        case ["v", number]:
            selected = index(number)
            typer.echo(f"Viewing candidate {selected}")
            _view_text(candidates[selected - 1].content)
        case ["d", left, right]:
            first, second = index(left), index(right)
            _compare_text(candidates[first - 1].content, candidates[second - 1].content, first, second)
        case _:
            raise ValueError
    return None


_COMPARE_CHARACTERS = 65_536
_COMPARE_LINES = 500


def _compare_text(left: str, right: str, left_index: int, right_index: int) -> None:
    for text in (left, right):
        # Count lines as the pager shows them: a final newline does not start another line.
        if len(text) > _COMPARE_CHARACTERS or text.count("\n") + (not text.endswith("\n")) > _COMPARE_LINES:
            typer.echo(
                f"Comparison limit is {_COMPARE_CHARACTERS:,} characters and {_COMPARE_LINES} lines per candidate. "
                "Use v N to view each candidate."
            )
            return
    if left == right:
        typer.echo("Candidate texts are identical.")
        return

    # Split on LF so controls stay visible in the pager and a final newline differs from its absence.
    before, after = left.split("\n"), right.split("\n")
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    rows = [f"--- Candidate {left_index}", f"+++ Candidate {right_index}"]
    for group in matcher.get_grouped_opcodes(n=2):
        rows.append(f"@@ line {group[0][1] + 1} -> line {group[0][3] + 1} @@")
        for tag, i, j, k, end in group:
            if tag == "equal":
                rows.extend(" " + line for line in before[i:j])
            if tag in {"delete", "replace"}:
                rows.extend("-" + line for line in before[i:j])
            if tag in {"insert", "replace"}:
                rows.extend("+" + line for line in after[k:end])
    _view_text("\n".join(rows))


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
