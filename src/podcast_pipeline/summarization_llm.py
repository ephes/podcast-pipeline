from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import suppress

import typer

from podcast_pipeline.domain.intermediate_formats import ChunkSummary, EpisodeSummary
from podcast_pipeline.domain.models import ProvenanceRef
from podcast_pipeline.draft_checkpoint import DraftCheckpoint
from podcast_pipeline.drafter_runner import DrafterRunner
from podcast_pipeline.file_inputs import FileGenerationChanged, read_regular_utf8, sha256_regular_file
from podcast_pipeline.prompting import (
    PromptRenderer,
    render_chunk_summary_prompt,
    render_episode_summary_prompt,
)
from podcast_pipeline.summary_artifacts import episode_summary_artifact_files
from podcast_pipeline.transcript_chunker import CHUNK_MANIFEST_MAX_BYTES, ChunkSourceChangedError, parse_chunk_manifest
from podcast_pipeline.workspace_store import (
    EpisodeWorkspaceLayout,
    EpisodeWorkspaceStore,
    atomic_write_text,
    preserve_files,
)

MAX_CHUNK_SOURCE_BYTES = 256 * 1024
MAX_SUMMARIZER_PROMPT_BYTES = 256 * 1024


_CHUNKS_CHANGED = "Transcript chunks changed or are unavailable. Retry summarization with the current transcript."


class SummarizationResourceError(RuntimeError):
    pass


class SummarizerAnswerError(ValueError):
    """The summarizer's answer has the right form but cannot be used."""


def _text_bytes(text: str) -> int:
    if len(text) > MAX_SUMMARIZER_PROMPT_BYTES:
        raise SummarizationResourceError("Summarizer prompt byte limit exceeded; reduce context and retry.")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError as exc:
        raise SummarizationResourceError("Summarizer context must be valid UTF-8.") from exc
    if size > MAX_SUMMARIZER_PROMPT_BYTES:
        raise SummarizationResourceError("Summarizer prompt byte limit exceeded; reduce context and retry.")
    return size


def _admit_hosts(hosts: Sequence[str] | None) -> None:
    total = 0
    for host in hosts or ():
        total += _text_bytes(host) + 2
        if total > MAX_SUMMARIZER_PROMPT_BYTES:
            raise SummarizationResourceError("Summarizer hosts exceed prompt byte limit.")


def _bounded_summaries_json(chunk_summaries: list[ChunkSummary]) -> str:
    # Serialize one model at a time, charging fragments before retaining/combining them.
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    parts = ["["]
    size = 2
    for index, summary in enumerate(chunk_summaries):
        if index:
            parts.append(",")
            size += 1
        for part in encoder.iterencode(summary.model_dump(mode="json")):
            size += _text_bytes(part)
            if size > MAX_SUMMARIZER_PROMPT_BYTES:
                raise SummarizationResourceError("Summary reduction source exceeds prompt byte limit.")
            parts.append(part)
    parts.append("]")
    return "".join(parts)


def _echo_progress(message: str) -> None:
    # stderr may be broken or closed while model work can still complete.
    with suppress(OSError, ValueError):
        typer.echo(message, err=True)


def _write_chunk_summary(layout: EpisodeWorkspaceLayout, summary: ChunkSummary) -> None:
    out_path = layout.chunk_summary_json_path(summary.chunk_id)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    dumped = json.dumps(summary.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    atomic_write_text(out_path, dumped)


def _check_unique_ids(chunk_ids: list[int]) -> None:
    seen_ids: set[int] = set()
    for chunk_id in chunk_ids:
        if chunk_id in seen_ids:
            raise ValueError(f"Duplicate summary chunk ID: {chunk_id}")
        seen_ids.add(chunk_id)


def _summarize_chunks(
    layout: EpisodeWorkspaceLayout,
    chunk_ids: list[int],
    runner: DrafterRunner,
    renderer: PromptRenderer,
    hosts: Sequence[str] | None,
    files: dict[str, str],
    source_changed: Callable[[], bool],
    checkpoint: DraftCheckpoint | None,
) -> Iterator[ChunkSummary]:
    _admit_hosts(hosts)

    for chunk_id in chunk_ids:
        chunk_path = layout.transcript_chunk_text_path(chunk_id)
        try:
            chunk_text = read_regular_utf8(chunk_path, max_bytes=MAX_CHUNK_SOURCE_BYTES)
        except (FileNotFoundError, FileGenerationChanged) as exc:
            raise ChunkSourceChangedError(_CHUNKS_CHANGED) from exc
        except (OSError, ValueError) as exc:
            if source_changed():
                raise ChunkSourceChangedError(_CHUNKS_CHANGED) from exc
            raise SummarizationResourceError(
                "Unusable chunk source: expected a readable regular UTF-8 file within the byte limit."
            ) from exc

        if hashlib.sha256(chunk_text.encode("utf-8")).hexdigest() != files[chunk_path.name]:
            raise ChunkSourceChangedError(_CHUNKS_CHANGED)

        prompt = render_chunk_summary_prompt(
            renderer=renderer,
            chunk_id=chunk_id,
            chunk_text=chunk_text,
            hosts=hosts,
        )
        _text_bytes(prompt.text)
        if checkpoint is not None:
            key = checkpoint.key("chunk_summary", chunk_id, prompt.text)
            saved = checkpoint.load_chunk_summary(chunk_id, key)
            if saved is not None:
                _echo_progress(f"  Reusing the saved summary of chunk {chunk_id}")
                yield saved
                continue
        _echo_progress(f"  Summarizing chunk {chunk_id}...")
        payload = runner.run(prompt.text)

        payload.setdefault("chunk_id", chunk_id)
        payload.setdefault("version", 1)
        payload.setdefault(
            "provenance",
            [ProvenanceRef(kind="llm_summarizer", ref="chunk_v1").model_dump(mode="json")],
        )

        summary = ChunkSummary.model_validate(payload)
        if summary.chunk_id != chunk_id:
            raise SummarizerAnswerError(f"Chunk summary identity does not match requested chunk {chunk_id}")

        if checkpoint is not None:
            checkpoint.save_chunk_summary(key, summary)
        yield summary


def reduce_chunk_summaries_to_episode_summary_llm(
    *,
    chunk_summaries: list[ChunkSummary],
    runner: DrafterRunner,
    renderer: PromptRenderer,
    hosts: Sequence[str] | None = None,
    checkpoint: DraftCheckpoint | None = None,
) -> EpisodeSummary:
    """Reduce all chunk summaries into a single episode summary via LLM."""
    _admit_hosts(hosts)
    summaries_json = _bounded_summaries_json(chunk_summaries)

    prompt = render_episode_summary_prompt(
        renderer=renderer,
        chunk_summaries_json=summaries_json,
        hosts=hosts,
    )
    _text_bytes(prompt.text)
    if checkpoint is not None:
        key = checkpoint.key("episode_summary", prompt.text)
        saved = checkpoint.load_episode_summary(key)
        if saved is not None:
            _echo_progress("  Reusing the saved episode summary")
            return saved
    _echo_progress("  Generating episode summary...")
    payload = runner.run(prompt.text)

    payload.setdefault("version", 1)
    payload.setdefault(
        "provenance",
        [ProvenanceRef(kind="llm_summarizer", ref="episode_v1").model_dump(mode="json")],
    )

    summary = EpisodeSummary.model_validate(payload)
    if checkpoint is not None:
        checkpoint.save_episode_summary(key, summary)
    return summary


def run_llm_summarization(
    *,
    layout: EpisodeWorkspaceLayout,
    chunk_ids: list[int],
    runner: DrafterRunner,
    renderer: PromptRenderer,
    hosts: Sequence[str] | None = None,
    checkpoint: DraftCheckpoint | None = None,
) -> EpisodeSummary:
    """Run the full LLM summarization pipeline: chunk summaries → episode summary.

    Writes all artifacts to the workspace and returns the episode summary. With a *checkpoint*, each
    finished summary is kept there, so that a resumed draft does not ask the model for it again.
    """
    _check_unique_ids(chunk_ids)
    store = EpisodeWorkspaceStore(layout.root)
    manifest_path = layout.transcript_chunks_dir / "complete.json"
    try:
        raw = read_regular_utf8(manifest_path, max_bytes=CHUNK_MANIFEST_MAX_BYTES)
        ids, files, _ = parse_chunk_manifest(raw)
    except (OSError, ValueError, KeyError) as exc:
        raise ChunkSourceChangedError(_CHUNKS_CHANGED) from exc
    if set(ids) != set(chunk_ids):
        raise ChunkSourceChangedError(_CHUNKS_CHANGED)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def source_changed() -> bool:
        try:
            return sha256_regular_file(manifest_path, max_bytes=CHUNK_MANIFEST_MAX_BYTES) != digest
        except (OSError, ValueError):
            return True

    chunk_summaries = list(
        _summarize_chunks(layout, chunk_ids, runner, renderer, hosts, files, source_changed, checkpoint)
    )

    episode_summary = reduce_chunk_summaries_to_episode_summary_llm(
        chunk_summaries=chunk_summaries,
        runner=runner,
        renderer=renderer,
        hosts=hosts,
        checkpoint=checkpoint,
    )

    try:
        summary_files = episode_summary_artifact_files(
            layout=layout, episode_summary=episode_summary, chunks_sha256=digest
        )
    except ValueError as exc:
        if checkpoint is not None:
            checkpoint.discard_episode_summary()  # A retry must be able to get a usable answer.
        raise SummarizerAnswerError(str(exc)) from exc
    chunk_paths = [layout.chunk_summary_json_path(item.chunk_id) for item in chunk_summaries]
    with store.publication_lock():
        if source_changed():
            raise ChunkSourceChangedError(_CHUNKS_CHANGED)
        # One rollback boundary: chunk summaries and the episode summary with its marker.
        with preserve_files([*chunk_paths, *summary_files]):
            for summary in chunk_summaries:
                _write_chunk_summary(layout, summary)
            for path, text in summary_files.items():
                atomic_write_text(path, text)

    return episode_summary
