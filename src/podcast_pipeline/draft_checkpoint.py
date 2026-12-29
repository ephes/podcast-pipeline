"""Private checkpoints of an interrupted draft or summary: finished summaries and asset candidates."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

from podcast_pipeline.agent_cli_config import AgentCliConfig
from podcast_pipeline.domain.intermediate_formats import ChunkSummary, EpisodeSummary
from podcast_pipeline.domain.models import AssetKind, Candidate
from podcast_pipeline.file_inputs import read_regular_utf8
from podcast_pipeline.tag_assets import TAG_ASSET_IDS
from podcast_pipeline.workspace_store import atomic_write_text

# One runner response fits 8 MiB; allow room for generated metadata.
_MAX_CHECKPOINT_BYTES = 16 * 1024 * 1024
_DIRECTORY = ".draft-candidates"
_SUMMARY_DIRECTORY = ".summary-parts"
_MARKER = "pending"
_START_FRESH = "Run podcast draft without --resume to start over."


class DraftCheckpointError(RuntimeError):
    pass


class _AssetSet(BaseModel):
    key: str
    candidates: list[Candidate]


class _SavedChunkSummary(BaseModel):
    key: str
    summary: ChunkSummary


class _SavedEpisodeSummary(BaseModel):
    key: str
    summary: EpisodeSummary


_SavedT = TypeVar("_SavedT", bound=BaseModel)


def _read_saved(path: Path, model: type[_SavedT]) -> _SavedT | None:
    try:
        return model.model_validate_json(read_regular_utf8(path, max_bytes=_MAX_CHECKPOINT_BYTES))
    except FileNotFoundError:
        return None
    except ValueError:
        # A new draft does not replace the saved parts of "Summarize Only".
        advice = (
            "Delete the file to generate this part again." if path.parent.name == _SUMMARY_DIRECTORY else _START_FRESH
        )
        raise DraftCheckpointError(f"Invalid draft checkpoint at {path}. {advice}") from None


@dataclass(frozen=True)
class DraftCheckpoint:
    directory: Path
    config: str

    def start_fresh(self) -> None:
        marker = self.directory / _MARKER
        marker.unlink(missing_ok=True)
        self.clear()
        atomic_write_text(marker, "pending\n")

    def clear(self) -> None:
        for asset in AssetKind:
            (self.directory / f"{asset.value}.json").unlink(missing_ok=True)
        for path in [self._episode_path, *self.directory.glob("chunk_*.json")]:
            path.unlink(missing_ok=True)

    def key(self, *inputs: object) -> str:
        data = json.dumps([1, self.config, *inputs], ensure_ascii=False)
        return hashlib.sha256(data.encode()).hexdigest()

    def load(self, asset: AssetKind, key: str, count: int) -> list[Candidate] | None:
        path = self.directory / f"{asset.value}.json"
        saved = _read_saved(path, _AssetSet)
        if saved is None or saved.key != key:
            return None
        candidates = saved.candidates
        if asset.value in TAG_ASSET_IDS:
            # Drafting leaves out tag candidates that the tag filter emptied; older versions saved them.
            candidates = [c for c in candidates if c.content]
            if not candidates:
                return None
            complete = len(candidates) <= count
        else:
            complete = len(candidates) == count
        if (
            not complete
            or len({c.candidate_id for c in candidates}) != len(candidates)
            or any(c.asset_id != asset for c in candidates)
        ):
            raise DraftCheckpointError(f"Incomplete draft checkpoint at {path}. {_START_FRESH}")
        return candidates

    def save(self, asset: AssetKind, key: str, candidates: list[Candidate]) -> None:
        saved = _AssetSet(key=key, candidates=candidates)
        atomic_write_text(self.directory / f"{asset.value}.json", saved.model_dump_json())

    def _chunk_path(self, chunk_id: int) -> Path:
        return self.directory / f"chunk_{chunk_id:04d}.json"

    def load_chunk_summary(self, chunk_id: int, key: str) -> ChunkSummary | None:
        saved = _read_saved(self._chunk_path(chunk_id), _SavedChunkSummary)
        if saved is None or saved.key != key or saved.summary.chunk_id != chunk_id:
            return None
        return saved.summary

    def save_chunk_summary(self, key: str, summary: ChunkSummary) -> None:
        saved = _SavedChunkSummary(key=key, summary=summary)
        atomic_write_text(self._chunk_path(summary.chunk_id), saved.model_dump_json())

    @property
    def _episode_path(self) -> Path:
        return self.directory / "episode_summary.json"

    def load_episode_summary(self, key: str) -> EpisodeSummary | None:
        saved = _read_saved(self._episode_path, _SavedEpisodeSummary)
        return saved.summary if saved is not None and saved.key == key else None

    def save_episode_summary(self, key: str, summary: EpisodeSummary) -> None:
        saved = _SavedEpisodeSummary(key=key, summary=summary)
        atomic_write_text(self._episode_path, saved.model_dump_json())

    def discard_episode_summary(self) -> None:
        self._episode_path.unlink(missing_ok=True)


def has_interrupted_draft(workspace: Path) -> bool:
    return (workspace / _DIRECTORY / _MARKER).is_file()


def first_candidates_path(workspace: Path) -> Path:
    """The candidate set a draft saves first; its size is the candidate count of the latest attempt."""
    return workspace / _DIRECTORY / f"{next(iter(AssetKind)).value}.json"


def drafter_config(drafter: AgentCliConfig) -> str:
    """The settings that shape the model output; a longer timeout on retry keeps completed work."""
    return json.dumps([drafter.command, list(drafter.args), drafter.kind])


@contextmanager
def summary_checkpoint(workspace: Path, *, config: str) -> Iterator[DraftCheckpoint]:
    """Continue an interrupted run that only summarizes, or start one.

    It has its own directory: summarizing again on purpose must neither reuse nor discard what a draft saved.
    """
    directory = workspace / _SUMMARY_DIRECTORY
    resume = (directory / _MARKER).is_file()
    with _checkpoint(directory, config=config, resume=resume) as checkpoint:
        if not resume:
            checkpoint.start_fresh()
        yield checkpoint


def draft_checkpoint(workspace: Path, *, config: str, resume: bool) -> AbstractContextManager[DraftCheckpoint]:
    return _checkpoint(workspace / _DIRECTORY, config=config, resume=resume)


@contextmanager
def _checkpoint(directory: Path, *, config: str, resume: bool) -> Iterator[DraftCheckpoint]:
    if resume and not directory.exists():
        raise DraftCheckpointError("No interrupted candidate generation. Run draft without --resume.")
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DraftCheckpointError("Candidate generation is already running for this workspace.") from None
        marker = directory / _MARKER
        if resume and not marker.is_file():
            raise DraftCheckpointError("No interrupted candidate generation. Run draft without --resume.")
        checkpoint = DraftCheckpoint(directory, config)
        yield checkpoint
        marker.unlink()
        checkpoint.clear()
    finally:
        os.close(fd)
