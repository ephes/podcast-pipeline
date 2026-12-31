import signal
import sys
from pathlib import Path
from types import FrameType
from typing import Annotated, Any
from uuid import UUID

import typer
from pydantic import ValidationError
from typer.core import TyperGroup

from podcast_pipeline.asset_candidates_stub import MAX_CANDIDATES_PER_ASSET
from podcast_pipeline.cms_compare import CmsPart


class _Commands(TyperGroup):
    """Report an unusable workspace file, such as a broken episode.yaml, that a command does not handle itself."""

    def invoke(self, ctx: Any) -> Any:
        try:
            return super().invoke(ctx)
        except Exception as exc:
            from podcast_pipeline.workspace_store import WorkspaceStoreError  # Not needed to print help.

            if not isinstance(exc, WorkspaceStoreError):
                raise
            first, *details = _exception_chain_messages(exc)
            typer.echo(f"Error: {first}", err=True)
            for detail in details:
                typer.echo(f"  {detail}", err=True)
            raise typer.Exit(code=1) from exc


# Crash reports never list local variables: they can hold API keys and tokens.
app = typer.Typer(cls=_Commands, add_completion=False, pretty_exceptions_show_locals=False)


@app.command()
def version() -> None:
    """Print version."""
    from podcast_pipeline import __version__

    typer.echo(__version__)


@app.command()
def init(
    *,
    episode_id: Annotated[
        str,
        typer.Option(help="Episode id to create a workspace for."),
    ],
    workspace: Annotated[
        Path | None,
        typer.Option(
            help="Episode workspace directory (default: ./episodes/<episode_id>).",
        ),
    ] = None,
) -> None:
    """Create a new episode workspace with the default layout."""
    from podcast_pipeline.entrypoints.init import run_init

    run_init(workspace=workspace, episode_id=episode_id, project_root=Path.cwd())


@app.command()
def ingest(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (must exist).",
        ),
    ],
    reaper_media_dir: Annotated[
        Path | None,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Reaper media directory containing source tracks.",
        ),
    ] = None,
    tracks_glob: Annotated[
        str | None,
        typer.Option(help="Glob for selecting track files in the Reaper media directory (default: *.flac)."),
    ] = None,
    recorder_zip: Annotated[
        Path | None,
        typer.Option(
            exists=True,
            dir_okay=False,
            help="ZIP exported by the podcast recorder; its tracks are unpacked into the workspace.",
        ),
    ] = None,
    replace_tracks: Annotated[
        bool,
        typer.Option(
            "--replace-tracks",
            help="With --recorder-zip: replace the tracks of another recording or source.",
        ),
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Preview track changes without writing anything.")
    ] = False,
) -> None:
    """Take the tracks of a Reaper media dir or a recorder ZIP into episode.yaml."""
    if (reaper_media_dir is None) == (recorder_zip is None):
        raise typer.BadParameter("Pass either --reaper-media-dir or --recorder-zip.")
    if recorder_zip is not None:
        if tracks_glob is not None:
            raise typer.BadParameter("--tracks-glob only applies to --reaper-media-dir.")
        from podcast_pipeline.entrypoints.ingest_recorder import run_recorder_ingest

        run_recorder_ingest(
            workspace=workspace, recorder_zip=recorder_zip, replace_tracks=replace_tracks, dry_run=dry_run
        )
        return
    if replace_tracks:
        raise typer.BadParameter("--replace-tracks only applies to --recorder-zip.")
    assert reaper_media_dir is not None

    from podcast_pipeline.entrypoints.ingest import run_ingest

    run_ingest(
        workspace=workspace,
        reaper_media_dir=reaper_media_dir,
        tracks_glob="*.flac" if tracks_glob is None else tracks_glob,
        dry_run=dry_run,
    )


@app.command()
def transcribe(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (must exist).",
        ),
    ],
    mode: Annotated[
        str,
        typer.Option(help="Transcript mode to generate (draft or final)."),
    ] = "draft",
    command: Annotated[
        str,
        typer.Option(help="Transcription CLI command (default: 'transcribe' from the podcast-transcript package)."),
    ] = "transcribe",
    arg: Annotated[
        list[str] | None,
        typer.Option(
            "--arg",
            help=(
                "Extra args for the transcription CLI (supports {audio_file}, {mode}, {output_dir}, {workspace}); "
                "recommended: --arg=--backend --arg=voxhelm."
            ),
        ),
    ] = None,
    timeout: Annotated[
        float,
        typer.Option(help="Transcription deadline in finite positive seconds (default: two hours)."),
    ] = 7200.0,
) -> None:
    """Run transcription for a workspace; recommended with podcast-transcript + Voxhelm."""
    from podcast_pipeline.entrypoints.transcribe import TranscribeConfig, TranscriptionMode, run_transcribe

    try:
        resolved_mode = TranscriptionMode(mode.strip().lower())
    except ValueError as exc:
        raise typer.BadParameter("mode must be 'draft' or 'final'") from exc

    config = TranscribeConfig(command=command, args=tuple(arg) if arg else None, timeout_seconds=timeout)
    run_transcribe(workspace=workspace, mode=resolved_mode, config=config)


@app.command()
def transcript_check(
    transcript: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="German transcript as WebVTT.")],
    *,
    audio: Annotated[
        Path, typer.Option(exists=True, dir_okay=False, help="The audio file the transcript was made from.")
    ],
    notes: Annotated[
        Path | None,
        typer.Option(exists=True, dir_okay=False, help="Show notes as text, Markdown or HTML: names and terms."),
    ] = None,
    output: Annotated[
        Path | None, typer.Option(help="Corrected transcript (default: next to the transcript, *.checked.vtt).")
    ] = None,
    workspace: Annotated[
        Path, typer.Option(exists=True, file_okay=False, help="Workspace whose agent settings apply.")
    ] = Path("."),
    force: Annotated[bool, typer.Option("--force", help="Replace the files of an earlier run.")] = False,
) -> None:
    """Correct misheard names and terms where the sound allows it (uses VOXHELM_API_BASE and VOXHELM_API_KEY)."""
    from podcast_pipeline.entrypoints.transcript_check import run_transcript_check

    run_transcript_check(
        transcript=transcript, audio=audio, notes=notes, output=output, workspace=workspace, force=force
    )


def _exception_chain_messages(exc: BaseException) -> list[str]:
    """Collect messages and notes along an exception's cause chain, without duplicates.

    Nested recovery failures keep the triggering error in ``__cause__`` and inner
    retained-backup paths in ``__notes__``; both must reach the operator.
    """
    messages: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for text in (str(current) or type(current).__name__, *getattr(current, "__notes__", ())):
            if text not in messages:
                messages.append(text)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return messages


@app.command()
def draft(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            help="Episode workspace directory (created if needed, reused if exists).",
        ),
    ],
    transcript: Annotated[
        Path | None,
        typer.Option(
            exists=True,
            dir_okay=False,
            help="Transcript .txt file to ingest (optional if workspace already has chunks).",
        ),
    ] = None,
    chapters: Annotated[
        Path | None,
        typer.Option(
            exists=True,
            dir_okay=False,
            help="Optional chapters .txt file.",
        ),
    ] = None,
    candidates_per_asset: Annotated[
        int,
        typer.Option("--candidates", "-n", min=1, max=MAX_CANDIDATES_PER_ASSET, help="Candidates per asset."),
    ] = 3,
    dry_run: Annotated[
        bool,
        typer.Option(help="Run draft without any external LLM calls (stub backend)."),
    ] = False,
    resume: Annotated[
        bool, typer.Option("--resume", help="Reuse the finished parts of an interrupted LLM draft.")
    ] = False,
    episode_id: Annotated[
        str,
        typer.Option(help="Episode id to write into the workspace."),
    ] = "demo_ep_001",
    timeout: Annotated[
        float | None,
        typer.Option(
            help=(
                "Timeout in seconds for each LLM CLI call. Defaults to $PODCAST_PIPELINE_AGENT_TIMEOUT, "
                "agents.<role>.timeout_seconds, or 900 (15 min). Must be finite and positive."
            ),
        ),
    ] = None,
    host: Annotated[
        list[str] | None,
        typer.Option(
            "--host",
            help="Host/speaker name (repeatable, e.g. --host Jochen --host Dominik).",
        ),
    ] = None,
) -> None:
    """Create draft candidates by running the text pipeline."""
    from podcast_pipeline.agent_cli_config import AgentCliConfigError, resolve_agent_timeout
    from podcast_pipeline.agent_runners import describe_answer_error
    from podcast_pipeline.asset_candidates_llm import DrafterAnswerError
    from podcast_pipeline.cli_process import AgentRunnerError
    from podcast_pipeline.draft_checkpoint import DraftCheckpointError
    from podcast_pipeline.entrypoints.draft_pipeline import run_draft_pipeline
    from podcast_pipeline.prompting import PromptInputError
    from podcast_pipeline.summarization_llm import SummarizationResourceError, SummarizerAnswerError
    from podcast_pipeline.summarization_stub import StubSummarizerConfig
    from podcast_pipeline.tag_assets import TagConfigError
    from podcast_pipeline.transcript_chunker import (
        ChunkerConfig,
        ChunkerResourceError,
        ChunkRecoveryError,
        ChunkSourceChangedError,
    )

    try:
        if timeout is not None:
            resolve_agent_timeout(timeout)
        run_draft_pipeline(
            dry_run=dry_run,
            resume=resume,
            workspace=workspace,
            episode_id=episode_id,
            transcript=transcript,
            chapters=chapters,
            candidates_per_asset=candidates_per_asset,
            chunker_config=ChunkerConfig(),
            summarizer_config=StubSummarizerConfig(),
            timeout_seconds=timeout,
            hosts=host if host else None,
        )
    except (
        DraftCheckpointError,
        AgentRunnerError,
        AgentCliConfigError,
        TagConfigError,
        PromptInputError,
        ChunkRecoveryError,
        ChunkerResourceError,
        ChunkSourceChangedError,
        DrafterAnswerError,
        SummarizationResourceError,
        SummarizerAnswerError,
    ) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    except ValidationError as exc:
        typer.echo(f"Error: {describe_answer_error(exc)}", err=True)
        raise typer.Exit(code=1) from exc


@app.command()
def review(
    *,
    fake_runner: Annotated[
        bool,
        typer.Option(
            help="Use built-in fake creator/reviewer runners (no Codex/Claude required).",
        ),
    ] = False,
    workspace: Annotated[
        Path | None,
        typer.Option(
            help="Episode workspace directory (default: create a new ./demo_workspace* directory).",
        ),
    ] = None,
    episode_id: Annotated[
        str,
        typer.Option(help="Episode id to write into the workspace."),
    ] = "demo_ep_001",
    asset_id: Annotated[
        str,
        typer.Option(help="Asset id to draft (default: description)."),
    ] = "description",
    max_iterations: Annotated[int, typer.Option(min=1, help="Maximum loop iterations.")] = 3,
) -> None:
    """Run the Creator/Reviewer loop for one asset."""
    from podcast_pipeline.agent_cli_config import AgentCliConfigError
    from podcast_pipeline.entrypoints.draft_demo import run_draft_demo
    from podcast_pipeline.prompting import PromptInputError

    try:
        run_draft_demo(
            fake_runner=fake_runner,
            workspace=workspace,
            episode_id=episode_id,
            asset_id=asset_id,
            max_iterations=max_iterations,
        )
    except (PromptInputError, AgentCliConfigError) as exc:
        typer.echo(f"Review stopped: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command()
def draft_candidates(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (must exist).",
        ),
    ],
    chapters: Annotated[
        Path | None,
        typer.Option(
            exists=True,
            dir_okay=False,
            help="Optional chapters .txt file (default: read from workspace).",
        ),
    ] = None,
    candidates_per_asset: Annotated[
        int,
        typer.Option("--candidates", "-n", min=1, max=MAX_CANDIDATES_PER_ASSET, help="Candidates per asset (1–10)."),
    ] = 3,
) -> None:
    """Generate stub candidates for testing. Use podcast draft for episode copy."""
    from podcast_pipeline.entrypoints.draft_candidates import run_draft_candidates

    run_draft_candidates(
        workspace=workspace,
        chapters=chapters,
        candidates_per_asset=candidates_per_asset,
    )


@app.command()
def pick(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (must exist).",
        ),
    ],
    asset_id: Annotated[
        str | None,
        typer.Option(help="Asset id to pick (default: all assets with candidates)."),
    ] = None,
    candidate_id: Annotated[
        UUID | None,
        typer.Option(help="Candidate id to select (requires --asset-id)."),
    ] = None,
    resume: Annotated[bool, typer.Option(help="Continue terminal picking, skipping verified selections.")] = False,
    web: Annotated[
        bool,
        typer.Option(help="Open a local web UI for full-text candidate comparison."),
    ] = False,
) -> None:
    """Select a candidate per asset and write copy/selected outputs."""
    if resume and (web or candidate_id is not None):
        raise typer.BadParameter("--resume cannot be combined with --web or --candidate-id")
    if web:
        if candidate_id is not None:
            raise typer.BadParameter("--candidate-id is not supported with --web")
        from podcast_pipeline.entrypoints.pick_web import run_pick_web

        run_pick_web(workspace=workspace, asset_id=asset_id)
    else:
        from podcast_pipeline.entrypoints.pick import run_pick

        run_pick(workspace=workspace, asset_id=asset_id, candidate_id=candidate_id, resume=resume)


@app.command()
def produce(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (default: current directory).",
        ),
    ] = Path("."),
    dry_run: Annotated[
        bool,
        typer.Option(help="Print the Auphonic payload JSON without calling the API."),
    ] = False,
    restart: Annotated[
        bool,
        typer.Option(
            help=(
                "Ignore the production UUID stored in state.json and start a new (paid) Auphonic production, "
                "for example after the stored one failed."
            ),
        ),
    ] = False,
    update: Annotated[
        bool,
        typer.Option(
            help=(
                "Update the production stored in state.json from episode.yaml (preset, metadata, chapters, "
                "per-track settings) and start it again without uploading the inputs. Re-running a finished "
                "production costs Auphonic credits again."
            ),
        ),
    ] = False,
    cleanup: Annotated[
        bool | None,
        typer.Option(
            "--cleanup/--no-cleanup",
            help=(
                "After the production finished and its outputs were downloaded, delete this workspace's "
                "superseded Auphonic productions (recorded in state.json; irreversible). "
                "Default: auphonic.cleanup_superseded from episode.yaml or the global config (off)."
            ),
            show_default=False,
        ),
    ] = None,
) -> None:
    """Start (or resume) the Auphonic production for an episode workspace and download its outputs."""
    from podcast_pipeline.entrypoints.produce import run_produce

    run_produce(workspace=workspace, dry_run=dry_run, restart=restart, update=update, cleanup=cleanup)


@app.command()
def auphonic_cleanup(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (default: current directory).",
        ),
    ] = Path("."),
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run/--delete",
            help=(
                "List the superseded Auphonic productions that would be deleted (default, no API call), "
                "or delete them from the Auphonic account (irreversible)."
            ),
        ),
    ] = True,
) -> None:
    """Delete the Auphonic productions this workspace created and later superseded (for example by --restart)."""
    from podcast_pipeline.entrypoints.produce import run_auphonic_cleanup

    run_auphonic_cleanup(workspace=workspace, dry_run=dry_run)


@app.command()
def cms_draft(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (default: current directory).",
        ),
    ] = Path("."),
    dry_run: Annotated[
        bool,
        typer.Option(help="Print the audio upload and episode payloads without loading the token or calling the API."),
    ] = False,
    new_audio: Annotated[
        bool,
        typer.Option(
            help=(
                "Upload the audio file again as a new Audio even if the draft already has one "
                "(needed after a new `podcast produce`: an Audio keeps its sound file)."
            ),
        ),
    ] = False,
    transcript: Annotated[
        bool,
        typer.Option(
            help="Also start transcript generation when the Audio is reused (it starts after every new upload).",
        ),
    ] = False,
    overwrite: Annotated[
        list[CmsPart] | None,
        typer.Option(
            help="Replace this part with the workspace copy even if it was edited on the site (can be repeated).",
        ),
    ] = None,
    keep: Annotated[
        list[CmsPart] | None,
        typer.Option(help="Leave this part as it is on the site and send the rest (can be repeated)."),
    ] = None,
) -> None:
    """Create or update the episode draft on a django-cast site through its editor API (never publishes)."""
    from podcast_pipeline.entrypoints.cms_draft import run_cms_draft

    run_cms_draft(
        workspace=workspace,
        dry_run=dry_run,
        new_audio=new_audio,
        transcript=transcript,
        overwrite=overwrite or (),
        keep=keep or (),
    )


@app.command()
def cms_publish(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (default: current directory).",
        ),
    ] = Path("."),
    yes: Annotated[
        bool,
        typer.Option("--yes", help="Publish without asking for confirmation."),
    ] = False,
) -> None:
    """Publish the episode draft created by `podcast cms-draft` after a confirmation."""
    from podcast_pipeline.entrypoints.cms_draft import run_cms_publish

    run_cms_publish(workspace=workspace, yes=yes)


@app.command()
def summarize(
    *,
    workspace: Annotated[
        Path,
        typer.Option(help="Episode workspace directory (must not exist)."),
    ],
    transcript: Annotated[
        Path,
        typer.Option(
            exists=True,
            dir_okay=False,
            help="Transcript .txt file to ingest.",
        ),
    ],
    dry_run: Annotated[
        bool,
        typer.Option(help="Run summarization without any external LLM calls (stub backend)."),
    ] = False,
    episode_id: Annotated[
        str,
        typer.Option(help="Episode id to write into the workspace."),
    ] = "demo_ep_001",
) -> None:
    """Chunk transcript and write stub summaries into the workspace."""
    from podcast_pipeline.entrypoints.summarize_demo import run_summarize_demo
    from podcast_pipeline.summarization_stub import StubSummarizerConfig
    from podcast_pipeline.transcript_chunker import ChunkerConfig, ChunkerResourceError

    try:
        run_summarize_demo(
            dry_run=dry_run,
            workspace=workspace,
            episode_id=episode_id,
            transcript=transcript,
            chunker_config=ChunkerConfig(),
            summarizer_config=StubSummarizerConfig(),
        )
    except ChunkerResourceError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


@app.command()
def check_examples(path: Annotated[Path, typer.Argument(help="Local few-shot JSONL file.")]) -> None:
    """Validate a few-shot dataset and count its records and distinct example IDs."""
    from podcast_pipeline.few_shot_selector import load_few_shot_records

    try:
        records = load_few_shot_records(path)
    except (OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    unique_ids = {record.example_id for record in records}
    typer.echo(f"Valid records: {len(records)}; unique example IDs: {len(unique_ids)}")


@app.command()
def rss_examples(
    *,
    feed_url: Annotated[
        str,
        typer.Option(help="Feed source URL used for example IDs."),
    ],
    output: Annotated[
        Path,
        typer.Option(help="Output JSONL path (few-shot dataset)."),
    ] = Path("datasets/rss_examples.jsonl"),
    feed_file: Annotated[Path | None, typer.Option(help="Read a saved RSS 2.0 or Atom 1.0 XML file offline.")] = None,
    feed_charset: Annotated[str | None, typer.Option(help="Original HTTP charset for a saved feed.")] = None,
    limit: Annotated[
        int,
        typer.Option(min=1, help="Maximum number of distinct usable episodes to export, in feed order."),
    ] = 25,
    timeout_seconds: Annotated[
        float,
        typer.Option(help="HTTP timeout in seconds."),
    ] = 20.0,
) -> None:
    """Export recent RSS or Atom episodes to a JSONL few-shot dataset."""
    from podcast_pipeline.entrypoints.rss_examples import run_rss_examples

    run_rss_examples(
        feed_file=feed_file,
        feed_charset=feed_charset,
        feed_url=feed_url,
        output=output,
        limit=limit,
        timeout_seconds=timeout_seconds,
    )


@app.command()
def cms_examples(
    *,
    api_url: Annotated[
        str,
        typer.Option(help="Wagtail/CMS API URL (episodes endpoint)."),
    ],
    output: Annotated[
        Path,
        typer.Option(help="Output JSONL path (few-shot dataset)."),
    ] = Path("datasets/cms_examples.jsonl"),
    limit: Annotated[
        int,
        typer.Option(min=1, help="Maximum number of usable episodes to export."),
    ] = 25,
    timeout_seconds: Annotated[
        float,
        typer.Option(help="HTTP timeout in seconds."),
    ] = 20.0,
    title_field: Annotated[
        str,
        typer.Option(help="Field name for the episode title."),
    ] = "title",
    summary_field: Annotated[
        str,
        typer.Option(help="Field name for the episode summary."),
    ] = "summary",
    description_field: Annotated[
        str,
        typer.Option(help="Field name for the episode description RichText."),
    ] = "description",
    shownotes_field: Annotated[
        str,
        typer.Option(help="Field name for the episode shownotes RichText."),
    ] = "shownotes",
    tags_field: Annotated[
        str,
        typer.Option(help="Field name for the CMS tags list."),
    ] = "tags",
    link_field: Annotated[
        str,
        typer.Option(help="Field name for the public URL."),
    ] = "url",
    slug_field: Annotated[
        str,
        typer.Option(help="Field name for the page slug."),
    ] = "slug",
    published_field: Annotated[
        str,
        typer.Option(help="Field name for the publish timestamp."),
    ] = "first_published_at",
    page_id_field: Annotated[
        str,
        typer.Option(help="Field name for the CMS page id."),
    ] = "id",
) -> None:
    """Fetch recent CMS episodes and write a JSONL few-shot dataset."""
    from podcast_pipeline.entrypoints.cms_examples import run_cms_examples

    run_cms_examples(
        api_url=api_url,
        output=output,
        limit=limit,
        timeout_seconds=timeout_seconds,
        title_field=title_field,
        summary_field=summary_field,
        description_field=description_field,
        shownotes_field=shownotes_field,
        tags_field=tags_field,
        link_field=link_field,
        slug_field=slug_field,
        published_field=published_field,
        page_id_field=page_id_field,
    )


@app.command()
def dashboard(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (must exist).",
        ),
    ],
) -> None:
    """Launch the web dashboard for the pipeline."""
    from podcast_pipeline.entrypoints.dashboard_web import run_dashboard

    run_dashboard(workspace=workspace)


@app.command()
def status(
    *,
    workspace: Annotated[
        Path,
        typer.Option(
            exists=True,
            file_okay=False,
            help="Episode workspace directory (default: current directory).",
        ),
    ] = Path("."),
) -> None:
    """Show review loop progress for each asset."""
    from podcast_pipeline.entrypoints.status import run_status

    run_status(workspace=workspace)


@app.command()
def precut(
    *,
    workspace: Annotated[Path, typer.Option(exists=True, file_okay=False)],
    project: Annotated[Path, typer.Option(exists=True, dir_okay=False, help="Live project pp_NN/pp_NN.RPP")],
    cuts: Annotated[Path, typer.Option(help="YAML or JSON relative to workspace")] = Path("cuts.yaml"),
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the edit plan without writing files.")] = False,
    install: Annotated[
        bool, typer.Option("--install", help="Back up the original once and replace the live RPP.")
    ] = False,
) -> None:
    """Preview approved cuts and optional candidates from the uncut recording."""
    import subprocess

    import yaml

    from podcast_pipeline.reaper.precut import precut as run_precut

    try:
        typer.echo(run_precut(workspace, project, cuts, dry_run=dry_run, install=install))
    except (OSError, ValueError, subprocess.CalledProcessError, yaml.YAMLError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc
    if not dry_run:
        typer.echo(f"Reports and previews: {workspace / 'precut'}")
    if install:
        typer.echo(f"Installed: {project}")


@app.command("reaper-audit")
def reaper_audit(
    *,
    root: Annotated[Path, typer.Option(exists=True, file_okay=False, help="REAPER Media directory")],
) -> None:
    """Print a read-only JSON inventory, media references and conditional move plan."""
    import json

    from podcast_pipeline.reaper.audit import audit

    try:
        typer.echo(json.dumps(audit(root), indent=2, ensure_ascii=False))
    except (OSError, ValueError) as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _interrupt_on_termination() -> list[int]:
    """Treat SIGTERM and SIGHUP like Ctrl-C, so that a running agent or transcriber is stopped, too.

    Returns a list that receives the number of the signal.
    """
    received: list[int] = []
    # A signal that the caller ignores (nohup) stays ignored.
    numbers = [n for n in (signal.SIGTERM, signal.SIGHUP) if signal.getsignal(n) == signal.SIG_DFL]

    def interrupt(number: int, _frame: FrameType | None) -> None:
        # A closing terminal can send several signals. Later ones must not interrupt the cleanup.
        for each in numbers:
            signal.signal(each, signal.SIG_IGN)
        received.append(number)
        raise KeyboardInterrupt

    for number in numbers:
        signal.signal(number, interrupt)
    return received


def main() -> None:
    received = _interrupt_on_termination()
    try:
        app()
    finally:
        if received:
            sys.exit(128 + received[0])
