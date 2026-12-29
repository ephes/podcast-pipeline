"""Background jobs of the dashboard: progress capture, outcome reporting and the stages themselves.

Every ``run_*_job`` runs in a worker thread. It captures its stderr output as job progress, then marks
the job as completed or failed under the context lock.
"""

from __future__ import annotations

import io
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import typer
from pydantic import ValidationError

from podcast_pipeline.agent_runners import describe_answer_error
from podcast_pipeline.asset_refine_llm import RefineRequest
from podcast_pipeline.cli_process import CLI_CLEANUP_SECONDS, CLI_TERMINATE_SECONDS, stop_cli_calls_when
from podcast_pipeline.dashboard_context import BackgroundJob, DashboardContext, ProgressEntry

_thread_local = threading.local()
_stderr_lock = threading.Lock()


def _to_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


class _StderrMultiplexer(io.TextIOBase):
    """Thread-aware stderr wrapper that routes writes to per-job captures.

    Job captures are tied to the installation that admitted the job.
    Other writes go to the original stderr.
    """

    def __init__(self, real_stderr: Any) -> None:
        self._real = real_stderr
        self.capture_owner = object()
        self.serve_count = 0

    # TextIOBase API
    def write(self, s: Any) -> int:
        text = _to_text(s)
        target = getattr(_thread_local, "capture", None)
        if target is not None and getattr(_thread_local, "capture_owner", None) is self.capture_owner:
            return int(target.write(text))
        return int(self._real.write(text))

    def flush(self) -> None:
        self._real.flush()

    def fileno(self) -> int:
        return int(self._real.fileno())

    def isatty(self) -> bool:
        return bool(self._real.isatty())


@contextmanager
def serve_stderr() -> Iterator[None]:
    """Share an installation across overlapping serves and restore it on final exit."""
    with _stderr_lock:
        wrapper = sys.stderr
        if not isinstance(wrapper, _StderrMultiplexer):
            wrapper = _StderrMultiplexer(wrapper)
            sys.stderr = wrapper
        wrapper.serve_count += 1
    try:
        yield
    finally:
        with _stderr_lock:
            wrapper.serve_count -= 1
            if wrapper.serve_count == 0 and sys.stderr is wrapper:
                sys.stderr = wrapper._real


def job_worker(target: Callable[..., None]) -> Callable[..., None]:
    """Bind ``target`` to the current stderr installation and fail its job if the thread dies early.

    Call it while admitting the job; run the result as ``worker(ctx, job, *args)`` in the job's thread.
    """
    stderr = sys.stderr
    capture_owner = stderr.capture_owner if isinstance(stderr, _StderrMultiplexer) else None

    def worker(ctx: DashboardContext, job: BackgroundJob, *args: Any) -> None:
        _thread_local.capture_owner = capture_owner
        try:
            with stop_cli_calls_when(ctx.closing):
                target(ctx, job, *args)
        finally:
            del _thread_local.capture_owner
            with ctx.lock:
                if job.status == "running":
                    job.error = "Background worker exited unexpectedly"
                    ctx.finish_job(job, "failed")

    return worker


def wait_for_stopped_jobs(ctx: DashboardContext) -> None:
    """Give running jobs the time to stop their agent or transcriber after ``ctx.closing`` turned true.

    Their threads end with the process, and nobody else would stop the command. A production runs no
    command: Auphonic goes on without the dashboard, and the next run resumes it.
    """
    deadline = time.monotonic() + CLI_TERMINATE_SECONDS + CLI_CLEANUP_SECONDS + 1
    for job in list(ctx.jobs.values()):
        if job.thread is not None and job.stage != "produce":
            job.thread.join(max(0.0, deadline - time.monotonic()))


class ProgressCapture(io.StringIO):
    """Captures typer.echo output and stores it as job progress."""

    def __init__(self, ctx: DashboardContext, job: BackgroundJob) -> None:
        super().__init__()
        self._ctx = ctx
        self._job = job

    def write(self, s: Any) -> int:
        text = _to_text(s)
        entry = ProgressEntry.from_text(text)
        if entry is not None:
            with self._ctx.lock:
                self._job.append_progress(entry)
        return len(text)


@contextmanager
def _captured_progress(ctx: DashboardContext, job: BackgroundJob) -> Iterator[None]:
    """Record this thread's stderr as progress. Leave the scope before taking the context lock."""
    _thread_local.capture = ProgressCapture(ctx, job)
    try:
        yield
    finally:
        _thread_local.capture = None


@contextmanager
def _reports_failure(ctx: DashboardContext, job: BackgroundJob) -> Iterator[None]:
    """Turn an exception of the job into its failed state and error text."""
    try:
        yield
    except Exception as exc:
        with ctx.lock:
            ctx.finish_job(job, "failed")
            job.error = _failure_text(exc, job)


def _failure_text(exc: Exception, job: BackgroundJob) -> str:
    if isinstance(exc, typer.Exit) and job.progress:
        # A command that exits has already printed its reason; the exception holds only the exit code.
        reason = job.progress[-1].text
    elif isinstance(exc, ValidationError):
        reason = describe_answer_error(exc)
    else:
        reason = str(exc)
    return "\n".join((reason, *getattr(exc, "__notes__", ())))


def run_regenerate_job(ctx: DashboardContext, job: BackgroundJob, asset_id: str, candidates_count: int) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.asset_candidates_llm import generate_single_asset_candidates_llm

        with _captured_progress(ctx, job):
            notes = ctx.get_editorial_notes(asset_id)
            new_candidates = generate_single_asset_candidates_llm(
                workspace=ctx.workspace,
                asset_id=asset_id,
                candidates_per_asset=candidates_count,
                editorial_notes=notes or None,
            )
            for c in new_candidates:
                ctx.store.write_candidate(c)

        with ctx.lock:
            ctx.reload_candidates()
            ctx.finish_job(job, "completed")
            job.result = {"candidates": len(new_candidates)}


def run_refine_job(ctx: DashboardContext, job: BackgroundJob, request: RefineRequest) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.asset_refine_llm import refine_asset_text

        with _captured_progress(ctx, job):
            candidate = refine_asset_text(workspace=ctx.workspace, request=request)

        with ctx.lock:
            ctx.add_candidate(candidate)
            ctx.finish_job(job, "completed")
            job.result = {"candidate_id": str(candidate.candidate_id)}


def run_draft_job(ctx: DashboardContext, job: BackgroundJob, candidates_count: int, timeout: float | None) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.draft_checkpoint import has_interrupted_draft
        from podcast_pipeline.entrypoints.draft_pipeline import run_llm_pipeline
        from podcast_pipeline.transcript_chunker import ChunkerConfig

        with _captured_progress(ctx, job):
            resume = has_interrupted_draft(ctx.workspace)
            if resume:
                typer.echo(
                    "Continuing the interrupted draft. To start over, run podcast draft without --resume.", err=True
                )
            run_llm_pipeline(
                resume=resume,
                store=ctx.store,
                candidates_per_asset=candidates_count,
                chunker_config=ChunkerConfig(),
                timeout_seconds=timeout,
            )

        with ctx.lock:
            ctx.reload_candidates()
            ctx.finish_job(job, "completed")


def run_summarize_job(ctx: DashboardContext, job: BackgroundJob) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.agent_cli_config import load_agent_cli_bundle
        from podcast_pipeline.draft_checkpoint import drafter_config, summary_checkpoint
        from podcast_pipeline.drafter_runner import DrafterCliRunner
        from podcast_pipeline.prompting import PromptRenderer, default_prompt_registry
        from podcast_pipeline.summarization_llm import run_llm_summarization
        from podcast_pipeline.transcript_chunker import discover_complete_chunk_ids

        with _captured_progress(ctx, job):
            drafter = load_agent_cli_bundle(workspace=ctx.workspace).drafter
            runner = DrafterCliRunner(config=drafter, cwd=str(ctx.workspace))
            renderer = PromptRenderer(default_prompt_registry())
            chunk_ids = discover_complete_chunk_ids(ctx.layout)
            if not chunk_ids:
                raise RuntimeError("No chunks found. Run draft or chunking first.")
            hosts = ctx.store.read_episode_hosts()
            with summary_checkpoint(ctx.workspace, config=drafter_config(drafter)) as checkpoint:
                run_llm_summarization(
                    layout=ctx.layout,
                    chunk_ids=chunk_ids,
                    runner=runner,
                    renderer=renderer,
                    hosts=hosts,
                    checkpoint=checkpoint,
                )

        with ctx.lock:
            ctx.finish_job(job, "completed")


def run_candidates_job(ctx: DashboardContext, job: BackgroundJob, candidates_count: int) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.entrypoints.draft_candidates import run_draft_candidates

        with _captured_progress(ctx, job):
            run_draft_candidates(
                workspace=ctx.workspace,
                chapters=None,
                candidates_per_asset=candidates_count,
            )

        with ctx.lock:
            ctx.reload_candidates()
            ctx.finish_job(job, "completed")


def run_review_job(ctx: DashboardContext, job: BackgroundJob, asset_id: str, max_iterations: int) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.agent_cli_config import load_agent_cli_bundle
        from podcast_pipeline.agent_runners import build_local_cli_runners
        from podcast_pipeline.episode_inputs import load_episode_context_from_workspace
        from podcast_pipeline.prompting import PromptRenderer, default_prompt_registry
        from podcast_pipeline.review_loop_engine import LoopOutcome
        from podcast_pipeline.review_loop_orchestrator import run_review_loop_orchestrator_with_previous

        with _captured_progress(ctx, job):
            creator, reviewer = build_local_cli_runners(
                layout=ctx.layout,
                bundle=load_agent_cli_bundle(workspace=ctx.workspace),
                renderer=PromptRenderer(default_prompt_registry()),
                episode_context=load_episode_context_from_workspace(ctx.layout),
            )
            # The resumed checkpoint is read under the review lock, so a concurrent run cannot skew it.
            protocol_state, previous = run_review_loop_orchestrator_with_previous(
                workspace=ctx.workspace,
                asset_id=asset_id,
                max_iterations=max_iterations,
                creator=creator,
                reviewer=reviewer,
            )

        with ctx.lock:
            ctx.reload_candidates()
            ctx.reload_workspace_state()
            outcome = protocol_state.decision.outcome if protocol_state.decision else "in_progress"
            job.result = {"outcome": outcome}
            message = "Review accepted the text and selected it."
            if (
                previous is not None
                and previous.decision is not None
                and len(protocol_state.iterations) == len(previous.iterations)
            ):
                # A persisted terminal decision is resumed, never re-reviewed.
                job.result["agent_calls"] = False
                message = job.result["note"] = (
                    f"Review already finished ({outcome}); no agent calls were made. "
                    f"Archive copy/protocol/{asset_id}/ to start a fresh review."
                )
            elif outcome != LoopOutcome.converged:
                message = job.result["note"] = (
                    "Review ended without an accepted text; the selection did not change. "
                    "Choose or edit a text under Pick."
                )
            entry = ProgressEntry.from_text(message)
            if entry is not None:
                job.append_progress(entry)
            ctx.finish_job(job, "completed")


def run_produce_job(ctx: DashboardContext, job: BackgroundJob) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.entrypoints.produce import run_produce

        with _captured_progress(ctx, job):
            run_produce(workspace=ctx.workspace, dry_run=False)
            typer.echo(f"Auphonic outputs: {ctx.layout.auphonic_outputs_dir}", err=True)

        with ctx.lock:
            ctx.finish_job(job, "completed")


def run_transcribe_job(ctx: DashboardContext, job: BackgroundJob, mode: str) -> None:
    with _reports_failure(ctx, job):
        from podcast_pipeline.entrypoints.transcribe import TranscribeConfig, TranscriptionMode, run_transcribe

        with _captured_progress(ctx, job):
            run_transcribe(
                workspace=ctx.workspace,
                mode=TranscriptionMode(mode.strip().lower()),
                config=TranscribeConfig(),
            )

        with ctx.lock:
            ctx.finish_job(job, "completed")
