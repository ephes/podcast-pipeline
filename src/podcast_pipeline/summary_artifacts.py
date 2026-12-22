"""Write, render and verify the episode summary files, whichever summarizer produced them."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Protocol, TypeVar

from podcast_pipeline import summary_inputs
from podcast_pipeline.control_json import load_control_json
from podcast_pipeline.domain.intermediate_formats import EpisodeSummary
from podcast_pipeline.file_inputs import read_regular_bytes, sha256_regular_file
from podcast_pipeline.markdown_html import markdown_to_deterministic_html
from podcast_pipeline.transcript_chunker import CHUNK_MANIFEST_MAX_BYTES
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout, atomic_write_text, preserve_files

_SUMMARY_MARKER_BYTES = 4096
_SUMMARY_MARKDOWN_BYTES = 32 * 1024 * 1024
_SUMMARY_HTML_BYTES = 64 * 1024 * 1024


def _wrap_html_document(fragment: str) -> str:
    fragment = fragment.rstrip()
    return (
        "\n".join(
            [
                "<!doctype html>",
                "<html>",
                "<body>",
                fragment,
                "</body>",
                "</html>",
            ],
        ).rstrip()
        + "\n"
    )


def _summary_artifact_digest(path: Path, text: str, *, max_bytes: int) -> str:
    data = text.encode("utf-8")
    if len(data) > max_bytes:
        raise ValueError(f"{path.name} exceeds the {max_bytes}-byte summary artifact limit")
    return hashlib.sha256(data).hexdigest()


def write_episode_summary_artifacts(
    *,
    layout: EpisodeWorkspaceLayout,
    episode_summary: EpisodeSummary,
    chunks_sha256: str | None = None,
) -> tuple[Path, Path, Path]:
    files = episode_summary_artifact_files(layout=layout, episode_summary=episode_summary, chunks_sha256=chunks_sha256)
    with preserve_files(list(files)):
        for path, text in files.items():
            atomic_write_text(path, text)
    return (
        layout.episode_summary_json_path(),
        layout.episode_summary_markdown_path(),
        layout.episode_summary_html_path(),
    )


def episode_summary_artifact_files(
    *,
    layout: EpisodeWorkspaceLayout,
    episode_summary: EpisodeSummary,
    chunks_sha256: str | None = None,
) -> dict[Path, str]:
    """Render the episode summary files in write order; the completion marker comes last."""
    json_path = layout.episode_summary_json_path()
    md_path = layout.episode_summary_markdown_path()
    html_path = layout.episode_summary_html_path()

    dumped = json.dumps(episode_summary.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"

    md_text = episode_summary.summary_markdown
    if not md_text.endswith("\n"):
        md_text += "\n"

    json_digest = _summary_artifact_digest(json_path, dumped, max_bytes=summary_inputs.MAX_SUMMARY_BYTES)
    try:
        load_control_json(dumped)
    except ValueError:
        raise ValueError(f"{json_path.name} exceeds the summary JSON admission limits or is invalid") from None
    md_digest = _summary_artifact_digest(md_path, md_text, max_bytes=_SUMMARY_MARKDOWN_BYTES)
    html_text = _wrap_html_document(markdown_to_deterministic_html(md_text))
    html_digest = _summary_artifact_digest(html_path, html_text, max_bytes=_SUMMARY_HTML_BYTES)
    files = {json_path: dumped, md_path: md_text, html_path: html_text}
    marker = layout.episode_summary_dir / "complete.json"
    chunk_manifest = layout.transcript_chunks_dir / "complete.json"
    if chunks_sha256 is None and chunk_manifest.exists():
        chunks_sha256 = sha256_regular_file(chunk_manifest, max_bytes=CHUNK_MANIFEST_MAX_BYTES)
    manifest = {
        "version": 1,
        "chunks_sha256": chunks_sha256,
        "files": {json_path.name: json_digest, md_path.name: md_digest, html_path.name: html_digest},
    }
    # No filesystem writes here: preserve_files creates the directory under the caller's lock.
    return {**files, marker: json.dumps(manifest, sort_keys=True) + "\n"}


_T_co = TypeVar("_T_co", covariant=True)


class _BoundedReader(Protocol[_T_co]):
    def __call__(self, path: Path, *, max_bytes: int) -> _T_co: ...


def load_complete_episode_summary(
    layout: EpisodeWorkspaceLayout,
    *,
    read_bytes: _BoundedReader[bytes] | None = None,
    digest_file: _BoundedReader[str] | None = None,
) -> EpisodeSummary | None:
    """Return the model from the exact JSON bytes bound by a complete receipt."""
    if read_bytes is None:
        read_bytes = read_regular_bytes
    if digest_file is None:
        digest_file = sha256_regular_file
    try:
        marker = load_control_json(
            read_bytes(layout.episode_summary_dir / "complete.json", max_bytes=_SUMMARY_MARKER_BYTES)
        )
        if not isinstance(marker, dict) or type(marker.get("version")) is not int or marker["version"] != 1:
            return None
        json_path = layout.episode_summary_json_path()
        markdown_path = layout.episode_summary_markdown_path()
        html_path = layout.episode_summary_html_path()
        files = marker.get("files")
        if not isinstance(files, dict) or set(files) != {json_path.name, markdown_path.name, html_path.name}:
            return None
        chunks_digest = digest_file(layout.transcript_chunks_dir / "complete.json", max_bytes=CHUNK_MANIFEST_MAX_BYTES)
        if marker.get("chunks_sha256") != chunks_digest:
            return None
        summary_json = read_bytes(json_path, max_bytes=summary_inputs.MAX_SUMMARY_BYTES)
        if files[json_path.name] != hashlib.sha256(summary_json).hexdigest():
            return None
        for path, limit in ((markdown_path, _SUMMARY_MARKDOWN_BYTES), (html_path, _SUMMARY_HTML_BYTES)):
            if files[path.name] != digest_file(path, max_bytes=limit):
                return None
        return EpisodeSummary.model_validate(load_control_json(summary_json))
    except (OSError, ValueError, RecursionError):
        return None
