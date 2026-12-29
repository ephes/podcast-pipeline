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
        recorded = _recorded_chunks_sha256(layout, read_bytes)
        return isinstance(recorded, str) and recorded != hashlib.sha256(chunks).hexdigest()
    except (OSError, ValueError, KeyError, TypeError):
        return False


def current_transcript_sha256(layout: EpisodeWorkspaceLayout) -> str | None:
    """Digest of the workspace transcript; None if there is no usable one."""
    try:
        return hashlib.sha256(
            read_regular_bytes(layout.transcript_path, max_bytes=DEFAULT_LIMITS.source_bytes)
        ).hexdigest()
    except (OSError, ValueError):
        return None


def summary_transcript_sha256(layout: EpisodeWorkspaceLayout) -> str | None:
    """Digest of the transcript that the summary was provably built from; None if its origin is unknown."""
    try:
        chunks = read_regular_bytes(layout.transcript_chunks_dir / "complete.json", max_bytes=CHUNK_MANIFEST_MAX_BYTES)
        if _recorded_chunks_sha256(layout, read_regular_bytes) != hashlib.sha256(chunks).hexdigest():
            return None
        return parse_chunk_manifest(chunks.decode("utf-8"))[2]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _recorded_chunks_sha256(layout: EpisodeWorkspaceLayout, read_bytes: _BytesReader) -> object:
    marker = load_control_json(
        read_bytes(layout.episode_summary_dir / "complete.json", max_bytes=SUMMARY_MARKER_BYTES)
    )
    return marker.get("chunks_sha256") if isinstance(marker, dict) else None


def load_workspace_episode_summary(layout: EpisodeWorkspaceLayout) -> EpisodeSummary:
    """Read a bounded summary snapshot of the current transcript, allowing callers to handle absence separately.

    Takes the publication lock, so that the summary and its digests belong together.
    """
    if not layout.episode_summary_json_path().exists():
        raise FileNotFoundError(layout.episode_summary_json_path())
    with EpisodeWorkspaceStore(layout.root).publication_lock():
        return read_workspace_episode_summary_unlocked(layout)


def read_workspace_episode_summary_unlocked(layout: EpisodeWorkspaceLayout) -> EpisodeSummary:
    """Like ``load_workspace_episode_summary``, for callers that hold the publication lock to read more with it."""
    summary_path = layout.episode_summary_json_path()
    if not summary_path.exists():
        raise FileNotFoundError(summary_path)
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
