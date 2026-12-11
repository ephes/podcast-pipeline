from __future__ import annotations

from contextlib import suppress
from pathlib import Path

import typer

from podcast_pipeline.asset_candidates_stub import (
    DraftCandidatesConfig,
    generate_draft_candidates,
    validate_candidate_count,
)
from podcast_pipeline.file_inputs import read_regular_utf8, read_workspace_utf8
from podcast_pipeline.summary_inputs import EpisodeSummaryInputError, load_workspace_episode_summary
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore

MAX_CHAPTER_BYTES = 1024 * 1024
MAX_CHAPTER_LINES = 200


def _chapter_lines(text: str) -> list[str]:
    physical_lines = text.splitlines()
    if len(physical_lines) > MAX_CHAPTER_LINES:
        raise typer.BadParameter("Chapters exceed the 200 physical line limit")
    return [stripped for line in physical_lines if (stripped := line.strip())]


def read_chapter_import(chapters: Path) -> tuple[str, list[str]]:
    try:
        text = read_regular_utf8(chapters, max_bytes=MAX_CHAPTER_BYTES)
    except (OSError, ValueError):
        raise typer.BadParameter("Invalid chapters: require coherent regular UTF-8 input within 1 MiB") from None
    return text, _chapter_lines(text)


def load_workspace_chapters(store: EpisodeWorkspaceStore, *, fallback_if_missing: bool = False) -> list[str]:
    from podcast_pipeline.dashboard_context import MAX_EPISODE_METADATA_BYTES

    default = "transcript/chapters.txt"
    with store.publication_lock():
        try:
            raw_inputs = store.read_episode_yaml(max_bytes=MAX_EPISODE_METADATA_BYTES).get("inputs")
        except (OSError, ValueError):
            raise typer.BadParameter("Invalid chapters: cannot read episode.yaml") from None
        reference = raw_inputs.get("chapters") if isinstance(raw_inputs, dict) else None
        paths = [reference] if isinstance(reference, str) else [default]
        if fallback_if_missing and default not in paths:
            paths.append(default)
        for path in paths:
            try:
                text = read_workspace_utf8(store.layout.root, Path(path), max_bytes=MAX_CHAPTER_BYTES)
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                raise typer.BadParameter(
                    "Invalid chapters: require coherent regular workspace UTF-8 input within 1 MiB"
                ) from None
            return _chapter_lines(text)
    return []


def run_draft_candidates(
    *,
    workspace: Path,
    chapters: Path | None,
    candidates_per_asset: int,
    chapters_lines: list[str] | None = None,
) -> None:
    validate_candidate_count(candidates_per_asset)
    store = EpisodeWorkspaceStore(workspace)
    try:
        episode_summary = load_workspace_episode_summary(store.layout)
    except FileNotFoundError:
        raise typer.BadParameter(f"Missing episode summary JSON: {store.layout.episode_summary_json_path()}") from None
    except EpisodeSummaryInputError as exc:
        raise typer.BadParameter(str(exc)) from None

    if chapters_lines is None:
        chapters_lines = read_chapter_import(chapters)[1] if chapters is not None else load_workspace_chapters(store)

    assets = generate_draft_candidates(
        episode_summary=episode_summary,
        chapters=chapters_lines,
        config=DraftCandidatesConfig(candidates_per_asset=candidates_per_asset),
    )

    confirmed: list[str] = []
    try:
        for _asset_id, candidates in sorted(assets.items()):
            for candidate in candidates:
                store.write_candidate(candidate, immutable=True)
                confirmed.append(str(candidate.candidate_id))
    except Exception:
        # A failure to report progress must preserve the publication error.
        with suppress(Exception):
            typer.echo("\n".join([f"Confirmed candidates: {len(confirmed)}", *confirmed]), err=True)
        raise

    typer.echo(f"Workspace: {workspace}")
    typer.echo(f"Wrote candidates: {len(confirmed)}")
