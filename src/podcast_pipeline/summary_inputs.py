"""Admission of the persisted episode summary for consumers of the standalone artifact."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Protocol

from podcast_pipeline.control_json import load_control_json
from podcast_pipeline.domain.intermediate_formats import EpisodeSummary
from podcast_pipeline.file_inputs import read_regular_bytes, read_workspace_utf8
from podcast_pipeline.transcript_chunker import CHUNK_MANIFEST_MAX_BYTES, DEFAULT_LIMITS, parse_chunk_manifest
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout, EpisodeWorkspaceStore

MAX_SUMMARY_BYTES = 1024 * 1024
SUMMARY_MARKER_BYTES = 4096


class EpisodeSummaryInputError(ValueError):
    """The summary exists but is outdated or cannot be read or validated safely."""


class _BytesReader(Protocol):
    def __call__(self, path: Path, *, max_bytes: int) -> bytes: ...


def is_summary_outdated(layout: EpisodeWorkspaceLayout, *, read_bytes: _BytesReader = read_regular_bytes) -> bool:
    """Whether the recorded digests prove that the summary was not built from the current transcript.

    A summary of unknown origin, for example without chunks, does not count as outdated.
    """
    try:
        chunks = read_bytes(layout.transcript_chunks_dir / "complete.json", max_bytes=CHUNK_MANIFEST_MAX_BYTES)
        _, _, source_digest = parse_chunk_manifest(chunks.decode("utf-8"))
        transcript = read_bytes(layout.transcript_path, max_bytes=DEFAULT_LIMITS.source_bytes)
        if hashlib.sha256(transcript).hexdigest() != source_digest:
            return True
        # An interrupted draft may have renewed the chunks, but not the summary yet.
        marker = load_control_json(
            read_bytes(layout.episode_summary_dir / "complete.json", max_bytes=SUMMARY_MARKER_BYTES)
        )
        recorded = marker.get("chunks_sha256") if isinstance(marker, dict) else None
        return isinstance(recorded, str) and recorded != hashlib.sha256(chunks).hexdigest()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def load_workspace_episode_summary(layout: EpisodeWorkspaceLayout) -> EpisodeSummary:
    """Read a bounded summary snapshot of the current transcript, allowing callers to handle absence separately.

    Takes the publication lock, so that the summary and its digests belong together.
    """
    summary_path = layout.episode_summary_json_path()
    if not summary_path.exists():
        raise FileNotFoundError(summary_path)
    with EpisodeWorkspaceStore(layout.root).publication_lock():
        if is_summary_outdated(layout):
            raise EpisodeSummaryInputError(
                "The episode summary belongs to an earlier transcript; run podcast draft to renew it"
            )
        return _read_summary(layout, summary_path)


def _read_summary(layout: EpisodeWorkspaceLayout, summary_path: Path) -> EpisodeSummary:
    try:
        text = read_workspace_utf8(layout.root, summary_path.relative_to(layout.root), max_bytes=MAX_SUMMARY_BYTES)
    except FileNotFoundError:
        raise
    except (OSError, ValueError):
        raise EpisodeSummaryInputError(
            "Invalid summary: require coherent regular workspace UTF-8 input within 1 MiB"
        ) from None
    try:
        return EpisodeSummary.model_validate(load_control_json(text))
    except ValueError:
        raise EpisodeSummaryInputError("Invalid or excessive summary JSON evidence") from None
