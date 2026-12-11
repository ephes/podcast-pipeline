from __future__ import annotations

import json
import os
import shutil
import stat
import uuid
from dataclasses import asdict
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
from podcast_pipeline.summarization_stub import StubSummarizerConfig, load_complete_episode_summary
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


def _discover_chunk_ids(store: EpisodeWorkspaceStore, config: ChunkerConfig | None = None) -> list[int]:
    return discover_complete_chunk_ids(store.layout, config=config)


def _open_or_create_workspace(
    *,
    workspace: Path,
    episode_id: str,
    transcript: Path | None,
    config: ChunkerConfig,
) -> EpisodeWorkspaceStore:
    """Open an existing workspace or create a new one."""
    if workspace.exists():
        store = EpisodeWorkspaceStore(workspace)
        typer.echo(f"Using existing workspace: {workspace}", err=True)
        if transcript is not None:
            _ingest_transcript(store=store, transcript=transcript, config=config)
    else:
        if transcript is None:
            typer.echo("--transcript is required when creating a new workspace", err=True)
            raise typer.Exit(code=2)
        with new_workspace(workspace) as staged:
            staged.write_episode_yaml({"episode_id": episode_id})
            _ingest_transcript(store=staged, transcript=transcript, config=config)
        store = EpisodeWorkspaceStore(workspace)
        typer.echo(f"Created workspace: {workspace}", err=True)
    return store


def _clear_stale_artifacts(store: EpisodeWorkspaceStore) -> None:
    """Remove existing chunks and summaries so they are rebuilt from a new transcript."""
    with store.publication_lock():
        _clear_stale_artifacts_unlocked(store)


def _clear_stale_artifacts_unlocked(store: EpisodeWorkspaceStore) -> None:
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


def _run_llm_pipeline(
    *,
    store: EpisodeWorkspaceStore,
    candidates_per_asset: int,
    chunker_config: ChunkerConfig,
    timeout_seconds: float | None,
    resume: bool = False,
    hosts: list[str] | None = None,
    chapters_lines: list[str] | None = None,
) -> None:
    """Run the real LLM-backed draft pipeline."""
    from podcast_pipeline.agent_cli_config import load_agent_cli_bundle, resolve_agent_timeout
    from podcast_pipeline.asset_candidates_llm import generate_draft_candidates_llm
    from podcast_pipeline.draft_checkpoint import draft_checkpoint
    from podcast_pipeline.drafter_runner import DrafterCliRunner
    from podcast_pipeline.prompting import PromptRenderer, default_prompt_registry
    from podcast_pipeline.summarization_llm import run_llm_summarization
    from podcast_pipeline.tag_assets import load_tag_settings
    from podcast_pipeline.transcript_chunker import write_transcript_chunks

    if chapters_lines is None:
        chapters_lines = load_workspace_chapters(store, fallback_if_missing=True)

    # Fall back to episode.yaml hosts if CLI didn't provide them
    if hosts is None:
        hosts = store.read_episode_hosts()

    workspace = store.layout.root

    bundle = load_agent_cli_bundle(workspace=workspace)
    tag_settings = load_tag_settings(workspace=workspace)
    renderer = PromptRenderer(default_prompt_registry())
    runner = DrafterCliRunner(
        config=bundle.drafter,
        timeout_seconds=timeout_seconds,
        cwd=str(workspace),
    )

    config = json.dumps(
        [asdict(bundle.drafter), resolve_agent_timeout(timeout_seconds, bundle.drafter)], sort_keys=True
    )
    with draft_checkpoint(workspace, config=config, resume=resume) as checkpoint:
        # Discover or create chunks
        chunk_ids = _discover_chunk_ids(store, chunker_config)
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
        )

        written = 0
        for _asset_id, candidates in sorted(assets.items()):
            for candidate in candidates:
                store.write_candidate(candidate, immutable=True)
                written += 1

    typer.echo(f"Workspace: {workspace}")
    typer.echo(f"Wrote candidates: {written}")
    typer.echo(f"Episode summary: {store.layout.episode_summary_markdown_path()}")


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
    store = _open_or_create_workspace(
        workspace=workspace,
        episode_id=episode_id,
        transcript=transcript,
        config=chunker_config,
    )

    if hosts:
        with store.update_episode_yaml() as episode_yaml:
            episode_yaml["hosts"] = hosts

    if imported is not None:
        _publish_chapters(store, imported[0])

    _run_llm_pipeline(
        store=store,
        chapters_lines=imported[1] if imported is not None else None,
        candidates_per_asset=candidates_per_asset,
        chunker_config=chunker_config,
        timeout_seconds=timeout_seconds,
        hosts=hosts,
        resume=resume,
    )
