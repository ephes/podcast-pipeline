"""Verify the paths, byte lengths and SHA-256 digests recorded by an Auphonic download."""

import re
import stat
from pathlib import Path

from podcast_pipeline.auphonic_api import AuphonicApiError
from podcast_pipeline.domain.models import AuphonicProductionRecord
from podcast_pipeline.file_inputs import sha256_regular_file
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout


def local_output_size(layout: EpisodeWorkspaceLayout, path: Path) -> int:
    try:
        # Lexical check only: `auphonic/` or `auphonic/outputs/` may be a
        # symlink (for example to an external media disk), as for downloads.
        if path.parent != layout.auphonic_outputs_dir:
            raise ValueError("path is outside the workspace output directory")
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("path is not a regular file")
        return info.st_size
    except (OSError, ValueError) as exc:
        raise AuphonicApiError(f"Cannot verify local Auphonic output {path}: {exc}") from exc


def has_complete_receipt(record: AuphonicProductionRecord) -> bool:
    return (
        bool(record.output_receipt)
        and record.output_sha256.keys() == record.output_receipt.keys()
        and all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in record.output_sha256.values())
    )


def local_output_problem(layout: EpisodeWorkspaceLayout, record: AuphonicProductionRecord) -> str | None:
    if not has_complete_receipt(record):
        return "incomplete SHA-256 output receipt; run `podcast produce` to download the outputs again"
    for relative, size in record.output_receipt.items():
        if Path(relative).is_absolute():
            return "the output receipt contains an absolute path; run `podcast produce` to refresh the outputs"
        path = layout.root / relative
        try:
            actual_size = local_output_size(layout, path)
        except AuphonicApiError as exc:
            return f"{exc}; run `podcast produce` to refresh the outputs"
        if actual_size != size:
            return f"local Auphonic output {path} changed size; run `podcast produce` to refresh the outputs"
        try:
            actual_digest = sha256_regular_file(path, max_bytes=size)
        except (OSError, ValueError) as exc:
            return f"Cannot verify local Auphonic output {path}: {exc}; run `podcast produce` to refresh the outputs"
        if actual_digest != record.output_sha256[relative]:
            return f"local Auphonic output {path} SHA-256 mismatch; run `podcast produce` to refresh the outputs"
    return None
