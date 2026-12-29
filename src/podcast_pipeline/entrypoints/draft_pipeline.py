from __future__ import annotations

import os
import shutil
import stat
import uuid
from pathlib import Path

import typer

from podcast_pipeline.asset_candidates_stub import validate_candidate_count
from podcast_pipeline.entrypoints.draft_candidates import (
    load_workspace_chapters,
    read_chapter_import,
    run_draft_candidates,
)
from podcast_pipeline.entrypoints.summarize_demo import run_summarize_demo
from podcast_pipeline.entrypoints.workspace_import import new_workspace
from podcast_pipeline.summarization_stub import StubSummarizerConfig
from podcast_pipeline.summary_artifacts import load_complete_episode_summary
from podcast_pipeline.summary_inputs import summary_transcript_sha256
from podcast_pipeline.transcript_chunker import (
    ChunkerConfig,
    chunk_transcript_text,
    discover_complete_chunk_ids,
    read_transcript_source,
)
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore, atomic_write_text


def _publish_chapters(store: EpisodeWorkspaceStore, text: str) -> None:
    chapters_path = store.layout.transcript_dir / "chapters.txt"

    def check_destination(_data: object) -> None:
        if chapters_path.parent.is_symlink():
            raise typer.BadParameter("Chapter destination directory must not be a symlink")
        try:
            mode = chapters_path.lstat().st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise typer.BadParameter("Chapter destination must be a regular file")

    with store.update_episode_yaml(preserve=[chapters_path], precondition=check_destination) as episode_yaml:
        atomic_write_text(chapters_path, text)
        inputs = episode_yaml.get("inputs")
        if not isinstance(inputs, dict):
            inputs = {}
        inputs = dict(inputs)
        inputs["chapters"] = str(chapters_path.relative_to(store.layout.root))
        episode_yaml["inputs"] = inputs


def _clear_stale_artifacts_unlocked(store: EpisodeWorkspaceStore) -> None:
    """Remove chunks and summaries built from the previous transcript. Call under the publication lock."""
    chunks_dir = store.layout.transcript_chunks_dir
    # Retained chunk backups were built from the transcript being invalidated; left behind
    # they would be mistaken for an interrupted swap once the canonical set is removed.
    # Retire them first so a removal failure leaves the canonical set and transcript intact.
    backups = sorted(chunks_dir.parent.glob(".chunks-previous-*")) if chunks_dir.parent.is_dir() else []
    for backup in backups:
        if backup.is_dir() and not backup.is_symlink():
            shutil.rmtree(backup)
        else:
            backup.unlink()
    if backups:
        typer.echo("Cleared stale chunk backups", err=True)
    if chunks_dir.exists():
        shutil.rmtree(chunks_dir)
        typer.echo("Cleared stale chunks", err=True)

    summaries_dir = store.layout.summaries_dir
    if summaries_dir.exists():
        shutil.rmtree(summaries_dir)
        typer.echo("Cleared stale summaries", err=True)


def _ingest_transcript(*, store: EpisodeWorkspaceStore, transcript: Path, config: ChunkerConfig | None = None) -> None:
    """Replace the workspace transcript and invalidate chunks and summaries.

    The source is copied completely into a sibling staging file before anything
    is removed, so a missing, unreadable or partially copied source leaves the
    workspace untouched. Chunks and summaries are removed before the staged
    transcript is published: the pipeline reuses whatever derived artifacts it
    finds, so they must never sit next to a transcript they were not built from.
    Passing the workspace transcript itself (or a hard link to it) changes nothing.
    """
    transcript_dir = store.layout.transcript_dir
    transcript_dest = transcript_dir / "transcript.txt"
    staged = transcript_dir / f".transcript.txt.{uuid.uuid4().hex}.tmp"

    if transcript.exists() and transcript_dest.exists() and transcript.samefile(transcript_dest):
        typer.echo("Transcript is already the workspace transcript; nothing to ingest", err=True)
        return
    text = read_transcript_source(transcript.resolve())
    store.read_episode_yaml()
    chunk_transcript_text(text, config=config or ChunkerConfig())
    transcript_dir.mkdir(parents=True, exist_ok=True)
    try:
        with staged.open("xb") as target:
            target.write(text.encode("utf-8"))
            target.flush()
            os.fsync(target.fileno())
        if transcript_dest.exists():
            shutil.copymode(transcript_dest, staged)
        with store.publication_lock():
            _clear_stale_artifacts_unlocked(store)
            os.replace(staged, transcript_dest)
    finally:
        staged.unlink(missing_ok=True)

    with store.update_episode_yaml() as episode_yaml:
        inputs = episode_yaml.get("inputs")
        if not isinstance(inputs, dict):
            inputs = {}
        inputs = dict(inputs)
        inputs["transcript"] = str(transcript_dest.relative_to(store.layout.root))
        episode_yaml["inputs"] = inputs


def _report_draft(store: EpisodeWorkspaceStore, written: int) -> None:
    typer.echo(f"Workspace: {store.layout.root}")
    typer.echo(f"Wrote candidates: {written}")
    typer.echo(f"Episode summary: {store.layout.episode_summary_markdown_path()}")
    selected = store.layout.copy_selected_dir
    if selected.is_dir() and any(selected.iterdir()):
        typer.echo(
            "The selected texts are unchanged. Compare them with the new candidates in `podcast pick`.", err=True
        )


def run_llm_pipeline(
    *,
    store: EpisodeWorkspaceStore,
    candidates_per_asset: int,
    chunker_config: ChunkerConfig,
    timeout_seconds: float | None,
    resume: bool = False,
    hosts: list[str] | None = None,
    imported_chapters: tuple[str, list[str]] | None = None,
    transcript: Path | None = None,
) -> None:
    """Run the real LLM-backed draft pipeline."""
    from podcast_pipeline.agent_cli_config import load_agent_cli_bundle
    from podcast_pipeline.asset_candidates_llm import generate_draft_candidates_llm
    from podcast_pipeline.draft_checkpoint import draft_checkpoint, drafter_config
    from podcast_pipeline.drafter_runner import DrafterCliRunner
    from podcast_pipeline.prompting import PromptRenderer, default_prompt_registry
    from podcast_pipeline.summarization_llm import run_llm_summarization
    from podcast_pipeline.tag_assets import load_tag_settings
    from podcast_pipeline.transcript_chunker import write_transcript_chunks

    workspace = store.layout.root

    bundle = load_agent_cli_bundle(workspace=workspace)
    tag_settings = load_tag_settings(workspace=workspace)
    renderer = PromptRenderer(default_prompt_registry())
    runner = DrafterCliRunner(
        config=bundle.drafter,
        timeout_seconds=timeout_seconds,
        cwd=str(workspace),
    )

    with draft_checkpoint(workspace, config=drafter_config(bundle.drafter), resume=resume) as checkpoint:
        if transcript is not None:
            _ingest_transcript(store=store, transcript=transcript, config=chunker_config)
        if hosts:
            with store.update_episode_yaml() as episode_yaml:
                episode_yaml["hosts"] = hosts
        else:
            hosts = store.read_episode_hosts()
        if imported_chapters is None:
            chapters_lines = load_workspace_chapters(store, fallback_if_missing=True)
        else:
            _publish_chapters(store, imported_chapters[0])
            chapters_lines = imported_chapters[1]
        if not resume:
            checkpoint.start_fresh()

        # Discover or create chunks
        chunk_ids = discover_complete_chunk_ids(store.layout, config=chunker_config)
        if not chunk_ids:
            transcript_path = store.layout.transcript_dir / "transcript.txt"
            if not transcript_path.exists():
                typer.echo(f"No transcript found at {transcript_path}", err=True)
                raise typer.Exit(code=2)
            typer.echo("Chunking transcript...", err=True)
            metas = write_transcript_chunks(
                layout=store.layout,
                transcript_path=transcript_path,
                config=chunker_config,
            )
            chunk_ids = [meta.chunk_id for meta in metas]

        typer.echo(f"Found {len(chunk_ids)} chunks", err=True)

        episode_summary = load_complete_episode_summary(store.layout)
        if episode_summary is not None:
            typer.echo("Episode summary already exists, skipping summarization", err=True)
        else:
            typer.echo("Running LLM summarization...", err=True)
            episode_summary = run_llm_summarization(
                layout=store.layout,
                chunk_ids=chunk_ids,
                runner=runner,
                renderer=renderer,
                hosts=hosts,
                checkpoint=checkpoint,
            )

        # Generate candidates
        typer.echo("Generating asset candidates...", err=True)
        assets = generate_draft_candidates_llm(
            episode_summary=episode_summary,
            chapters=chapters_lines,
            candidates_per_asset=candidates_per_asset,
            runner=runner,
            renderer=renderer,
            hosts=hosts,
            tag_settings=tag_settings,
            checkpoint=checkpoint,
            transcript_sha256=summary_transcript_sha256(store.layout),
        )

        written = 0
        for _asset_id, candidates in sorted(assets.items()):
            for candidate in candidates:
                store.write_candidate(candidate, immutable=True)
                written += 1

    _report_draft(store, written)


def run_draft_pipeline(
    *,
    dry_run: bool,
    workspace: Path,
    episode_id: str,
    transcript: Path | None,
    chapters: Path | None,
    candidates_per_asset: int,
    chunker_config: ChunkerConfig,
    summarizer_config: StubSummarizerConfig,
    timeout_seconds: float | None = None,
    resume: bool = False,
    hosts: list[str] | None = None,
) -> None:
    validate_candidate_count(candidates_per_asset)
    if dry_run and resume:
        raise typer.BadParameter("--resume requires an LLM draft.")
    imported = read_chapter_import(chapters) if chapters is not None else None
    if dry_run:
        if transcript is None:
            typer.echo("--transcript is required for --dry-run", err=True)
            raise typer.Exit(code=2)
        run_summarize_demo(
            dry_run=True,
            workspace=workspace,
            episode_id=episode_id,
            transcript=transcript,
            chunker_config=chunker_config,
            summarizer_config=summarizer_config,
        )

        dry_store = EpisodeWorkspaceStore(workspace)
        if hosts:
            with dry_store.update_episode_yaml() as episode_yaml:
                episode_yaml["hosts"] = hosts

        if imported is not None:
            _publish_chapters(dry_store, imported[0])

        run_draft_candidates(
            workspace=workspace,
            chapters=None,
            chapters_lines=imported[1] if imported is not None else None,
            candidates_per_asset=candidates_per_asset,
        )
        return

    # --- Real LLM pipeline ---
    if not workspace.exists() and not resume:
        if transcript is None:
            typer.echo("--transcript is required when creating a new workspace", err=True)
            raise typer.Exit(code=2)
        with new_workspace(workspace) as staged:
            staged.write_episode_yaml({"episode_id": episode_id})
            _ingest_transcript(store=staged, transcript=transcript, config=chunker_config)
        transcript = None
        typer.echo(f"Created workspace: {workspace}", err=True)
    else:
        typer.echo(f"Using existing workspace: {workspace}", err=True)

    run_llm_pipeline(
        store=EpisodeWorkspaceStore(workspace),
        transcript=transcript,
        imported_chapters=imported,
        candidates_per_asset=candidates_per_asset,
        chunker_config=chunker_config,
        timeout_seconds=timeout_seconds,
        hosts=hosts,
        resume=resume,
    )
