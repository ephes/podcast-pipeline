from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from podcast_pipeline import summarization_llm
from podcast_pipeline.domain.intermediate_formats import ChunkSummary
from podcast_pipeline.entrypoints.draft_pipeline import _ingest_transcript
from podcast_pipeline.prompting import PromptRenderer, default_prompt_registry
from podcast_pipeline.summarization_llm import (
    reduce_chunk_summaries_to_episode_summary_llm,
    run_llm_summarization,
)
from podcast_pipeline.summary_artifacts import load_complete_episode_summary
from podcast_pipeline.transcript_chunker import ChunkerConfig, ChunkSourceChangedError, write_transcript_chunks
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout, EpisodeWorkspaceStore


class FakeDrafterRunner:
    """Test double that returns scripted JSON responses."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self._pos = 0
        self.prompts: list[str] = []

    def run(self, prompt_text: str) -> dict[str, Any]:
        self.prompts.append(prompt_text)
        if self._pos >= len(self._responses):
            raise IndexError(f"FakeDrafterRunner exhausted after {self._pos} calls")
        resp = self._responses[self._pos]
        self._pos += 1
        return dict(resp)


def test_run_llm_summarization_keeps_the_requested_chunk_order(tmp_path: Path) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("first second")
    write_transcript_chunks(
        layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig(max_tokens=1, overlap_tokens=0)
    )
    runner = FakeDrafterRunner(
        [
            {"chunk_id": 2, "summary_markdown": "Zwei", "bullets": ["Thema X"], "entities": ["Thema X"]},
            {"chunk_id": 1, "summary_markdown": "Eins", "bullets": ["Willkommen"], "entities": ["Podcast"]},
            {"summary_markdown": "Folge"},
        ]
    )

    episode = run_llm_summarization(
        layout=layout, chunk_ids=[2, 1], runner=runner, renderer=PromptRenderer(default_prompt_registry())
    )

    assert episode.summary_markdown == "Folge"
    saved = [ChunkSummary.model_validate_json(layout.chunk_summary_json_path(n).read_text()) for n in (1, 2)]
    assert [(item.chunk_id, item.bullets, item.entities) for item in saved] == [
        (1, ["Willkommen"], ["Podcast"]),
        (2, ["Thema X"], ["Thema X"]),
    ]
    reduction = runner.prompts[2]
    assert reduction.index("Zwei") < reduction.index("Eins")


def test_failed_publication_keeps_the_previous_summaries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("one chunk")
    write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig())

    def summarize(name: str) -> None:
        run_llm_summarization(
            layout=layout,
            chunk_ids=[1],
            runner=FakeDrafterRunner([{"summary_markdown": f"{name} chunk"}, {"summary_markdown": f"{name} episode"}]),
            renderer=PromptRenderer(default_prompt_registry()),
        )

    def saved() -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in layout.summaries_dir.rglob("*") if path.is_file()}

    summarize("old")
    before = saved()
    write = summarization_llm.atomic_write_text

    def fail_on_marker(path: Path, text: str) -> None:
        if path.name == "complete.json":
            raise OSError("synthetic publication failure")
        write(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(summarization_llm, "atomic_write_text", fail_on_marker)
        with pytest.raises(OSError, match="synthetic publication failure"):
            summarize("new")
    assert saved() == before

    summarize("new")
    assert "new chunk" in layout.chunk_summary_json_path(1).read_text()
    assert "new episode" in layout.episode_summary_markdown_path().read_text()


def test_reduce_chunk_summaries_to_episode_summary_llm() -> None:
    chunk_summaries = [
        ChunkSummary(
            chunk_id=1,
            summary_markdown="## Chunk 1\n\nBegrüßung\n",
            bullets=["Willkommen"],
            entities=["Podcast"],
        ),
        ChunkSummary(
            chunk_id=2,
            summary_markdown="## Chunk 2\n\nThema X\n",
            bullets=["Thema X"],
            entities=["Thema X"],
        ),
    ]

    response: dict[str, Any] = {
        "summary_markdown": "# Episode\n\nBegrüßung und Thema X\n",
        "key_points": ["Willkommen", "Thema X besprochen"],
        "topics": ["Podcast", "Thema X"],
    }

    runner = FakeDrafterRunner([response])
    renderer = PromptRenderer(default_prompt_registry())

    episode = reduce_chunk_summaries_to_episode_summary_llm(
        chunk_summaries=chunk_summaries,
        runner=runner,
        renderer=renderer,
    )

    assert episode.key_points == ["Willkommen", "Thema X besprochen"]
    assert episode.topics == ["Podcast", "Thema X"]
    assert "Begrüßung" in episode.summary_markdown

    # Verify the prompt included chunk summaries
    assert len(runner.prompts) == 1
    assert "chunk_id" in runner.prompts[0]


def test_duplicate_chunk_ids_are_rejected_before_reading_sources(tmp_path: Path) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    runner = FakeDrafterRunner([])

    with pytest.raises(ValueError, match="Duplicate summary chunk ID: 2"):
        run_llm_summarization(
            layout=layout,
            chunk_ids=[2, 1, 2],
            runner=runner,
            renderer=PromptRenderer(default_prompt_registry()),
        )

    assert not runner.prompts
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("stream_error", [BrokenPipeError, ValueError])
def test_summary_progress_write_failure_preserves_all_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stream_error: type[Exception]
) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("first second")
    write_transcript_chunks(
        layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig(max_tokens=1, overlap_tokens=0)
    )

    failed_writes: list[str] = []

    class FailingProgressStream(io.StringIO):
        def write(self, text: str) -> int:
            if runner.prompts:
                failed_writes.append(text.strip())
                raise stream_error("Progress stream unavailable")
            return super().write(text)

    progress = FailingProgressStream()
    monkeypatch.setattr(sys, "stderr", progress)
    runner = FakeDrafterRunner(
        [
            {"summary_markdown": "First chunk"},
            {"summary_markdown": "Second chunk"},
            {"summary_markdown": "Episode summary"},
        ]
    )

    summary = run_llm_summarization(
        layout=layout,
        chunk_ids=[1, 2],
        runner=runner,
        renderer=PromptRenderer(default_prompt_registry()),
    )

    assert "Summarizing chunk 1" in progress.getvalue()
    assert failed_writes == ["Summarizing chunk 2...", "Generating episode summary..."]
    assert len(runner.prompts) == 3
    assert "First chunk" in runner.prompts[2]
    assert "Second chunk" in runner.prompts[2]
    assert summary.summary_markdown == "Episode summary"
    assert layout.chunk_summary_json_path(1).is_file()
    assert layout.chunk_summary_json_path(2).is_file()
    assert layout.episode_summary_json_path().is_file()
    assert layout.episode_summary_markdown_path().is_file()
    assert layout.episode_summary_html_path().is_file()


@pytest.mark.parametrize("finish_b", [False, True])
def test_transcript_replaced_during_reduction(tmp_path: Path, finish_b: bool) -> None:
    store = EpisodeWorkspaceStore(tmp_path / "workspace")
    store.write_episode_yaml({"episode_id": "test"})
    layout = store.layout
    renderer = PromptRenderer(default_prompt_registry())

    def ingest(name: str) -> None:
        source = tmp_path / name
        source.write_text(name)
        _ingest_transcript(store=store, transcript=source)
        write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig())

    def summarize(runner: FakeDrafterRunner) -> None:
        run_llm_summarization(layout=layout, chunk_ids=[1], renderer=renderer, runner=runner)

    def responses(name: str) -> list[dict[str, Any]]:
        return [{"summary_markdown": f"Chunk {name}"}, {"summary_markdown": f"Episode {name}"}]

    saved_b: dict[Path, bytes] = {}
    visible_during_reduction: list[Path] = []

    class ReplacingRunner(FakeDrafterRunner):
        def run(self, prompt_text: str) -> dict[str, Any]:
            if self.prompts:
                visible_during_reduction.extend(layout.chunk_summaries_dir.glob("*.json"))
                ingest("B")
                if finish_b:
                    summarize(FakeDrafterRunner(responses("B")))
                    saved_b.update({p: p.read_bytes() for p in layout.summaries_dir.rglob("*") if p.is_file()})
            return super().run(prompt_text)

    ingest("A")
    with pytest.raises(ChunkSourceChangedError, match="Transcript chunks changed"):
        summarize(ReplacingRunner(responses("A")))
    assert not visible_during_reduction
    if finish_b:
        assert saved_b == {p: p.read_bytes() for p in layout.summaries_dir.rglob("*") if p.is_file()}
    else:
        assert load_complete_episode_summary(layout) is None
        assert not layout.chunk_summary_json_path(1).exists()
        summarize(FakeDrafterRunner(responses("B")))
    current = load_complete_episode_summary(layout)
    assert current is not None and current.summary_markdown == "Episode B"
    assert json.loads(layout.chunk_summary_json_path(1).read_bytes())["summary_markdown"] == "Chunk B"


def test_changed_chunk_text_is_rejected_before_model_call(tmp_path: Path) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("original")
    write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig())
    layout.transcript_chunk_text_path(1).write_text("replacement")
    runner = FakeDrafterRunner([])
    with pytest.raises(ChunkSourceChangedError, match="Transcript chunks changed"):
        run_llm_summarization(
            layout=layout, chunk_ids=[1], renderer=PromptRenderer(default_prompt_registry()), runner=runner
        )
    assert not runner.prompts
    assert not layout.summaries_dir.exists()


def test_chunk_swapped_while_reading_reports_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("original")
    write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig())
    opened_chunk = layout.transcript_chunk_text_path(1).stat()
    original_read = os.read
    swapped = False

    def replace_after_read(fd: int, size: int) -> bytes:
        nonlocal swapped
        data = original_read(fd, size)
        if not swapped and os.path.samestat(opened_chunk, os.fstat(fd)):
            swapped = True
            layout.transcript_path.write_text("replacement")
            write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig())
        return data

    monkeypatch.setattr(os, "read", replace_after_read)
    runner = FakeDrafterRunner([])
    with pytest.raises(ChunkSourceChangedError, match="Transcript chunks changed"):
        run_llm_summarization(
            layout=layout, chunk_ids=[1], renderer=PromptRenderer(default_prompt_registry()), runner=runner
        )
    assert swapped and not runner.prompts
    assert not layout.summaries_dir.exists()


def test_backup_cleanup_failure_keeps_one_summary_generation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("original")
    write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig())
    renderer = PromptRenderer(default_prompt_registry())

    def summarize(name: str) -> None:
        runner = FakeDrafterRunner([{"summary_markdown": f"Chunk {name}"}, {"summary_markdown": f"Episode {name}"}])
        run_llm_summarization(layout=layout, chunk_ids=[1], renderer=renderer, runner=runner)

    summarize("old")
    original_unlink = Path.unlink

    def failing_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.startswith(".backup-"):
            raise OSError("backup cleanup failed")
        original_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    with pytest.raises(OSError, match="backup cleanup failed"):
        summarize("new")
    monkeypatch.setattr(Path, "unlink", original_unlink)
    current = load_complete_episode_summary(layout)
    chunk = json.loads(layout.chunk_summary_json_path(1).read_bytes())["summary_markdown"]
    assert current is not None
    assert (current.summary_markdown, chunk) == ("Episode new", "Chunk new")


def test_unreadable_chunk_after_replacement_reports_conflict(tmp_path: Path) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("first second")
    config = ChunkerConfig(max_tokens=1, overlap_tokens=0)
    write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=config)

    class ReplacingRunner(FakeDrafterRunner):
        def run(self, prompt_text: str) -> dict[str, Any]:
            if not self.prompts:
                layout.transcript_path.write_text("third fourth")
                write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=config)
                layout.transcript_chunk_text_path(2).write_bytes(b"x" * (256 * 1024 + 1))
            return super().run(prompt_text)

    runner = ReplacingRunner([{"summary_markdown": "Chunk 1"}])
    with pytest.raises(ChunkSourceChangedError, match="Transcript chunks changed"):
        run_llm_summarization(
            layout=layout, chunk_ids=[1, 2], renderer=PromptRenderer(default_prompt_registry()), runner=runner
        )
    assert len(runner.prompts) == 1


def test_summary_directory_is_created_only_under_the_publication_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = EpisodeWorkspaceLayout(root=tmp_path)
    layout.transcript_dir.mkdir()
    layout.transcript_path.write_text("original")
    write_transcript_chunks(layout=layout, transcript_path=layout.transcript_path, config=ChunkerConfig())
    original_lock = EpisodeWorkspaceStore.publication_lock
    seen: list[bool] = []

    def recording_lock(self: EpisodeWorkspaceStore) -> Any:
        seen.append(layout.summaries_dir.exists())
        return original_lock(self)

    monkeypatch.setattr(EpisodeWorkspaceStore, "publication_lock", recording_lock)
    runner = FakeDrafterRunner([{"summary_markdown": "Chunk"}, {"summary_markdown": "Episode"}])
    run_llm_summarization(
        layout=layout, chunk_ids=[1], renderer=PromptRenderer(default_prompt_registry()), runner=runner
    )
    assert seen == [False]
    assert load_complete_episode_summary(layout) is not None
