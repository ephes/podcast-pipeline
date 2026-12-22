"""Private per-asset checkpoints for an interrupted candidate generation."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from podcast_pipeline.domain.models import AssetKind, Candidate
from podcast_pipeline.file_inputs import read_regular_utf8
from podcast_pipeline.tag_assets import TAG_ASSET_IDS
from podcast_pipeline.workspace_store import atomic_write_text


class DraftCheckpointError(RuntimeError):
    pass


class _AssetSet(BaseModel):
    key: str
    candidates: list[Candidate]


@dataclass(frozen=True)
class DraftCheckpoint:
    directory: Path
    config: str

    def start_fresh(self) -> None:
        marker = self.directory / "pending"
        marker.unlink(missing_ok=True)
        for asset in AssetKind:
            (self.directory / f"{asset.value}.json").unlink(missing_ok=True)
        atomic_write_text(marker, "pending\n")

    def key(self, *inputs: object) -> str:
        data = json.dumps([1, self.config, *inputs], ensure_ascii=False)
        return hashlib.sha256(data.encode()).hexdigest()

    def load(self, asset: AssetKind, key: str, count: int) -> list[Candidate] | None:
        path = self.directory / f"{asset.value}.json"
        try:
            # One runner response fits 8 MiB; allow room for generated metadata.
            saved = _AssetSet.model_validate_json(read_regular_utf8(path, max_bytes=16 * 1024 * 1024))
        except FileNotFoundError:
            return None
        except ValueError:
            raise DraftCheckpointError(f"Invalid draft checkpoint at {path}. Start a fresh draft.") from None
        if saved.key != key:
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
            raise DraftCheckpointError(f"Incomplete draft checkpoint at {path}. Start a fresh draft.")
        return candidates

    def save(self, asset: AssetKind, key: str, candidates: list[Candidate]) -> None:
        saved = _AssetSet(key=key, candidates=candidates)
        atomic_write_text(self.directory / f"{asset.value}.json", saved.model_dump_json())


@contextmanager
def draft_checkpoint(workspace: Path, *, config: str, resume: bool) -> Iterator[DraftCheckpoint]:
    directory = workspace / ".draft-candidates"
    if resume and not directory.exists():
        raise DraftCheckpointError("No interrupted candidate generation. Run draft without --resume.")
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DraftCheckpointError("Candidate generation is already running for this workspace.") from None
        marker = directory / "pending"
        if resume and not marker.is_file():
            raise DraftCheckpointError("No interrupted candidate generation. Run draft without --resume.")
        yield DraftCheckpoint(directory, config)
        marker.unlink()
        for asset in AssetKind:
            (directory / f"{asset.value}.json").unlink(missing_ok=True)
    finally:
        os.close(fd)
