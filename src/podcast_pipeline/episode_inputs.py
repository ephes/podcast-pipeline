"""Read the chapters, transcript and hosts that ``episode.yaml`` names, for drafting and review prompts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import typer
import yaml

from podcast_pipeline.file_inputs import read_workspace_utf8
from podcast_pipeline.prompting import render_episode_context
from podcast_pipeline.summary_inputs import EpisodeSummaryInputError, read_workspace_episode_summary_unlocked
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout, EpisodeWorkspaceStore

MAX_CHAPTER_BYTES = 1024 * 1024
MAX_CHAPTER_LINES = 200


def read_chapter_text(root: Path, reference: Path) -> str:
    """Read a chapter file inside the workspace; raise OSError or ValueError when it is unusable."""
    return read_workspace_utf8(root, reference, max_bytes=MAX_CHAPTER_BYTES)


def chapter_lines(text: str) -> list[str]:
    """Return the non-empty chapter lines; raise ValueError for more physical lines than allowed."""
    physical_lines = text.splitlines()
    if len(physical_lines) > MAX_CHAPTER_LINES:
        raise ValueError("Chapter line limit exceeded")
    return [stripped for line in physical_lines if (stripped := line.strip())]


def load_episode_context_from_workspace(layout: EpisodeWorkspaceLayout) -> str | None:
    """Render summary, chapters, transcript excerpt and hosts for review prompts.

    Every part is optional and left out when it is missing or unreadable. Returns None without any part.
    """
    # A transcription publishes transcript, chapters and references under this lock, so all parts belong together.
    with EpisodeWorkspaceStore(layout.root).publication_lock():
        summary, key_points, omitted = _read_episode_summary(layout)
        metadata = _read_episode_metadata(layout)
        raw_inputs = metadata.get("inputs")
        inputs = raw_inputs if isinstance(raw_inputs, dict) else {}
        chapters = _read_input_file(layout.root, inputs, "chapters")
        transcript = _read_input_file(layout.root, inputs, "transcript")
    if omitted is not None:
        # Only now: in the dashboard, reporting takes a lock whose holders may wait for the publication lock.
        typer.echo(f"Review: optional episode summary omitted ({omitted}).", err=True)
    hosts = metadata.get("hosts")
    named_hosts = isinstance(hosts, list) and all(isinstance(host, str) for host in hosts)

    context = render_episode_context(
        summary=summary,
        key_points=key_points,
        chapters=chapters,
        transcript_excerpt=transcript,
        hosts=hosts if named_hosts else None,
    )
    return context if context else None


def _read_episode_summary(layout: EpisodeWorkspaceLayout) -> tuple[str | None, list[str] | None, str | None]:
    """Load summary and key points of an admitted episode summary, or the reason why it is left out."""
    try:
        summary = read_workspace_episode_summary_unlocked(layout)
    except FileNotFoundError:
        return None, None, None
    except EpisodeSummaryInputError as exc:
        return None, None, str(exc)
    return summary.summary_markdown, summary.key_points, None


def _read_episode_metadata(layout: EpisodeWorkspaceLayout) -> dict[str, Any]:
    if not layout.episode_yaml.exists():
        return {}
    try:
        data = yaml.safe_load(layout.episode_yaml.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_input_file(root: Path, inputs: dict[str, Any], key: str) -> str | None:
    """Read a text file referenced in episode.yaml inputs by key."""
    rel = inputs.get(key)
    if not isinstance(rel, str):
        return None
    path = root / rel
    if not path.exists():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
