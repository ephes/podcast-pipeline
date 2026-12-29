from __future__ import annotations

import asyncio
import json
import signal
import socket
import sys
import threading
from collections.abc import Awaitable, Callable, Coroutine
from functools import wraps
from pathlib import Path
from types import FrameType
from typing import Any, TypeVar

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from podcast_pipeline.control_json import decode_strict_json, json_depth_allowed
from podcast_pipeline.dashboard_context import (
    PROGRESS_TRUNCATED,
    BackgroundJob,
    DashboardContext,
    EpisodeMetadataError,
    SelectedArtifactError,
)
from podcast_pipeline.entrypoints import dashboard_jobs
from podcast_pipeline.local_web_guard import (
    RESPONSE_SECURITY_HEADERS,
    SESSION_BOOTSTRAP_PAGE,
    SESSION_HEADER,
    check_request,
    check_session,
    new_session_token,
    open_in_browser,
    session_bootstrap_cookie,
    session_url,
)
from podcast_pipeline.pick_core import CandidateCatalogTooLarge
from podcast_pipeline.workspace_store import WorkspaceStoreError

_IDLE_TIMEOUT_SECONDS = 60 * 60  # 1 hour without an open page or a running job
_IDLE_CHECK_SECONDS = 5.0
_DASHBOARD_HTML_PATH = Path(__file__).parent.parent / "static" / "dashboard.html"
_DEFAULT_CANDIDATES = 3
MAX_CANDIDATES = 10
_DEFAULT_REVIEW_ITERATIONS = 3
MAX_REVIEW_ITERATIONS = 10
MAX_JSON_BODY_BYTES = 64 * 1024
REQUEST_BODY_TIMEOUT_SECONDS = 10.0
_T = TypeVar("_T")


def _bounded_int(value: Any, *, default: int, maximum: int) -> int:
    """Coerce a client-supplied count into ``1..maximum`` (``default`` when missing or invalid)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return default
    return min(int(value), maximum)


class _LocalRequestGuardMiddleware:
    """Reject DNS-rebinding, cross-origin, non-JSON state-changing and token-less requests.

    The opening ``GET /?token=...`` request sets the session cookie and forwards to ``/``.
    Every HTTP response, rejections included, gets the anti-framing and no-sniff headers.
    ``on_accepted`` is called for every other request.
    """

    def __init__(
        self, app: ASGIApp, *, expected_port: int | None, session_token: str, on_accepted: Callable[[], None]
    ) -> None:
        self.app = app
        self.on_accepted = on_accepted
        self.expected_port = expected_port
        self.session_token = session_token

    async def __call__(self, scope: Scope, receive: Receive, original_send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, original_send)
            return

        response_started = False

        async def send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                response_headers = MutableHeaders(scope=message)
                for name, value in RESPONSE_SECURITY_HEADERS:
                    response_headers[name] = value
            await original_send(message)

        headers = Headers(scope=scope)
        rejection = check_request(
            method=scope["method"],
            host=headers.get("host"),
            origin=headers.get("origin"),
            sec_fetch_site=headers.get("sec-fetch-site"),
            content_type=headers.get("content-type"),
            expected_port=self.expected_port,
        )
        if rejection is None:
            set_cookie = session_bootstrap_cookie(
                method=scope["method"],
                path=scope["path"],
                query_string=scope.get("query_string", b"").decode("latin-1"),
                token=self.session_token,
                port=self.expected_port,
            )
            if set_cookie is not None:
                bootstrap = HTMLResponse(
                    SESSION_BOOTSTRAP_PAGE,
                    headers={"Set-Cookie": set_cookie, "Cache-Control": "no-store"},
                )
                await bootstrap(scope, receive, send)
                return
            rejection = check_session(
                token=self.session_token,
                cookie_header=headers.get("cookie"),
                header_token=headers.get(SESSION_HEADER),
                port=self.expected_port,
            )
        if rejection is not None:
            response = JSONResponse({"error": rejection.message}, status_code=rejection.status)
            await response(scope, receive, send)
            return
        self.on_accepted()
        try:
            await self.app(scope, receive, send)
        except Exception:
            # Answer an unhandled error here, with the security headers, instead of in
            # Starlette's outer error middleware; re-raise so it is still logged.
            if not response_started:
                await PlainTextResponse("Internal Server Error", status_code=500)(scope, receive, send)
            raise


def _start_daemon_thread(target: Callable[..., Any], *args: Any) -> threading.Thread:
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return thread


class _RequestRejected(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


async def _read_json_object(request: Request) -> dict[str, Any]:
    """Read one bounded JSON object from the request body, or raise _RequestRejected."""
    raw = bytearray()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + REQUEST_BODY_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout_at(deadline):
            async for chunk in request.stream():
                # A ready receive may not yield control to the timeout callback.
                if loop.time() >= deadline:
                    raise TimeoutError
                if len(raw) + len(chunk) > MAX_JSON_BODY_BYTES:
                    raise _RequestRejected("JSON body exceeds 64 KiB limit", 413)
                raw.extend(chunk)
    except TimeoutError:
        raise _RequestRejected("Request body timed out", 408) from None
    except ClientDisconnect:
        raise _RequestRejected("Client disconnected", 400) from None
    try:
        payload = decode_strict_json(raw.decode("utf-8"))
        depth_allowed = json_depth_allowed(payload)
    except (ValueError, UnicodeError, RecursionError):
        raise _RequestRejected("Invalid JSON", 400) from None
    if not isinstance(payload, dict):
        raise _RequestRejected("Expected JSON object", 400)
    if not depth_allowed:
        raise _RequestRejected("JSON nesting exceeds 64 levels", 400)
    return payload


def _with_json_object(
    handler: Callable[[_DashboardApi, Request, dict[str, Any]], Awaitable[Response]],
) -> Callable[[_DashboardApi, Request], Coroutine[Any, Any, Response]]:
    """Pass the request's JSON object to ``handler``, or answer why the body was refused."""

    @wraps(handler)
    async def handle(self: _DashboardApi, request: Request) -> Response:
        try:
            payload = await _read_json_object(request)
        except _RequestRejected as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status_code)
        return await handler(self, request, payload)

    return handle


class _DashboardApi:
    def __init__(
        self,
        *,
        ctx: DashboardContext,
        on_done: Callable[[], None] | None,
    ) -> None:
        self.ctx = ctx
        self.on_done = on_done
        self._shutdown_requested = False

    def _locked_call(self, operation: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """Run one cohesive storage operation under the context lock, in a worker thread."""
        with self.ctx.lock:
            return operation(*args, **kwargs)

    def _start_job(self, stage: str, target: Callable[..., Any], *args: Any) -> Response:
        """Start ``target`` while the dashboard is open and the stage is available."""
        with self.ctx.lock:
            if self._shutdown_requested:
                return JSONResponse({"error": "Dashboard is shutting down"}, status_code=503)
            running = self.ctx.running_job(stage)
            if running is not None:
                return JSONResponse(
                    {
                        "error": f"A {running.stage} job is already running; conflicts with {stage}",
                        "job_id": running.job_id,
                    },
                    status_code=409,
                )
            job = self.ctx.create_job(stage)
            try:
                job.thread = _start_daemon_thread(dashboard_jobs.job_worker(target), self.ctx, job, *args)
            except Exception:
                job.error = "Could not start background worker"
                self.ctx.finish_job(job, "failed")
                return JSONResponse({"error": job.error, "job_id": job.job_id}, status_code=503)
        return JSONResponse({"ok": True, "job_id": job.job_id})

    def serve_html(self, _request: Request) -> Response:
        try:
            html = _DASHBOARD_HTML_PATH.read_text(encoding="utf-8")
        except OSError as exc:
            return PlainTextResponse(f"Failed to load dashboard.html: {exc}", status_code=500)
        return HTMLResponse(html)

    def serve_status(self, _request: Request) -> Response:
        try:
            return JSONResponse(self.ctx.get_status_json())
        except (SelectedArtifactError, CandidateCatalogTooLarge):
            raise
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    def serve_episode(self, _request: Request) -> Response:
        with self.ctx.lock:
            data = self.ctx.get_episode_json()
            return JSONResponse(data)

    @_with_json_object
    async def handle_update_episode(self, _request: Request, payload: dict[str, Any]) -> Response:
        try:
            error = await run_in_threadpool(self._locked_call, self.ctx.update_episode, payload)
            if error:
                return JSONResponse({"error": error}, status_code=400)
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)

    def serve_assets(self, _request: Request) -> Response:
        with self.ctx.lock:
            data = self.ctx.get_assets_json()
            return JSONResponse(data)

    @_with_json_object
    async def handle_select(self, _request: Request, payload: dict[str, Any]) -> Response:
        asset_id = payload.get("asset_id")
        candidate_id = payload.get("candidate_id")
        if not isinstance(asset_id, str) or not isinstance(candidate_id, str):
            return JSONResponse({"error": "Missing asset_id or candidate_id"}, status_code=400)

        error = await run_in_threadpool(self._locked_call, self.ctx.select_candidate, asset_id, candidate_id)

        if error:
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse({"ok": True})

    def handle_delete_candidate(self, request: Request) -> Response:
        asset_id = request.path_params["asset_id"]
        candidate_id = request.path_params["candidate_id"]

        try:
            with self.ctx.lock:
                error = self.ctx.delete_candidate(asset_id, candidate_id)
        except WorkspaceStoreError as exc:
            return JSONResponse({"error": str(exc)}, status_code=500)
        if error:
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse({"ok": True})

    def serve_asset_notes(self, request: Request) -> Response:
        asset_id = request.path_params["asset_id"]
        with self.ctx.lock:
            data = self.ctx.get_asset_notes_json(asset_id)
            return JSONResponse(data)

    def serve_asset_tags(self, request: Request) -> Response:
        asset_id = request.path_params["asset_id"]
        with self.ctx.lock:
            data = self.ctx.get_asset_tags_json(asset_id)
            return JSONResponse(data)

    @_with_json_object
    async def handle_put_notes(self, request: Request, payload: dict[str, Any]) -> Response:
        asset_id = request.path_params["asset_id"]
        notes = payload.get("notes", "")
        if not isinstance(notes, str):
            return JSONResponse({"error": "notes must be a string"}, status_code=400)

        try:
            await run_in_threadpool(self._locked_call, self.ctx.set_editorial_notes, asset_id, notes)
        except WorkspaceStoreError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True})

    def handle_delete_notes(self, request: Request) -> Response:
        asset_id = request.path_params["asset_id"]
        try:
            with self.ctx.lock:
                self.ctx.clear_editorial_notes(asset_id)
        except WorkspaceStoreError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"ok": True})

    @_with_json_object
    async def handle_put_tags(self, request: Request, payload: dict[str, Any]) -> Response:
        asset_id = request.path_params["asset_id"]
        tags_raw = payload.get("tags")
        if not isinstance(tags_raw, list) or not all(isinstance(tag, str) for tag in tags_raw):
            return JSONResponse({"error": "tags must be a list of strings"}, status_code=400)

        error = await run_in_threadpool(self._locked_call, self.ctx.set_selected_tags, asset_id, tags_raw)
        if error:
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse({"ok": True})

    @_with_json_object
    async def handle_put_selection(self, request: Request, payload: dict[str, Any]) -> Response:
        asset_id = request.path_params["asset_id"]
        text = payload.get("text")
        based_on = payload.get("based_on_candidate_id")
        if not isinstance(text, str):
            return JSONResponse({"error": "text must be a string"}, status_code=400)
        if based_on is not None and not isinstance(based_on, str):
            return JSONResponse({"error": "based_on_candidate_id must be a string"}, status_code=400)

        error = await run_in_threadpool(self._locked_call, self.ctx.select_custom_text, asset_id, text, based_on)
        if error:
            return JSONResponse({"error": error}, status_code=400)
        return JSONResponse({"ok": True})

    @_with_json_object
    async def handle_refine(self, request: Request, payload: dict[str, Any]) -> Response:
        asset_id = request.path_params["asset_id"]
        instruction = payload.get("instruction")
        candidate_id = payload.get("candidate_id")
        text = payload.get("text")
        if not isinstance(instruction, str):
            return JSONResponse({"error": "instruction must be a string"}, status_code=400)
        if candidate_id is not None and not isinstance(candidate_id, str):
            return JSONResponse({"error": "candidate_id must be a string"}, status_code=400)
        if text is not None and not isinstance(text, str):
            return JSONResponse({"error": "text must be a string"}, status_code=400)

        prepared = await run_in_threadpool(
            self._locked_call, self.ctx.prepare_refine, asset_id, instruction, candidate_id, text
        )
        if isinstance(prepared, str):
            return JSONResponse({"error": prepared}, status_code=400)
        return await run_in_threadpool(self._start_job, f"refine:{asset_id}", dashboard_jobs.run_refine_job, prepared)

    @_with_json_object
    async def handle_regenerate(self, request: Request, payload: dict[str, Any]) -> Response:
        asset_id = request.path_params["asset_id"]
        candidates_count = _bounded_int(payload.get("candidates"), default=_DEFAULT_CANDIDATES, maximum=MAX_CANDIDATES)
        return await run_in_threadpool(
            self._start_job, f"regenerate:{asset_id}", dashboard_jobs.run_regenerate_job, asset_id, candidates_count
        )

    @_with_json_object
    async def handle_draft(self, _request: Request, payload: dict[str, Any]) -> Response:
        candidates_count = _bounded_int(payload.get("candidates"), default=_DEFAULT_CANDIDATES, maximum=MAX_CANDIDATES)
        timeout = payload.get("timeout")
        if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
            timeout = None

        return await run_in_threadpool(
            self._start_job, "draft", dashboard_jobs.run_draft_job, candidates_count, timeout
        )

    @_with_json_object
    async def handle_draft_summarize(self, _request: Request, _payload: dict[str, Any]) -> Response:
        return await run_in_threadpool(self._start_job, "summarize", dashboard_jobs.run_summarize_job)

    @_with_json_object
    async def handle_draft_candidates(self, _request: Request, payload: dict[str, Any]) -> Response:
        candidates_count = _bounded_int(payload.get("candidates"), default=_DEFAULT_CANDIDATES, maximum=MAX_CANDIDATES)
        return await run_in_threadpool(
            self._start_job, "candidates", dashboard_jobs.run_candidates_job, candidates_count
        )

    @_with_json_object
    async def handle_review(self, _request: Request, payload: dict[str, Any]) -> Response:
        asset_id = payload.get("asset_id")
        if not isinstance(asset_id, str) or not asset_id.strip():
            return JSONResponse({"error": "Missing asset_id"}, status_code=400)
        max_iterations = _bounded_int(
            payload.get("max_iterations"), default=_DEFAULT_REVIEW_ITERATIONS, maximum=MAX_REVIEW_ITERATIONS
        )
        return await run_in_threadpool(
            self._start_job, f"review:{asset_id}", dashboard_jobs.run_review_job, asset_id, max_iterations
        )

    def handle_produce_preview(self, _request: Request) -> Response:
        try:
            from podcast_pipeline.auphonic_payload import build_auphonic_payload

            with self.ctx.lock:
                data = self.ctx.read_episode_metadata() or {}
                payload = build_auphonic_payload(
                    episode_yaml=data,
                    workspace=self.ctx.workspace,
                )
                return JSONResponse(payload)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @_with_json_object
    async def handle_produce(self, _request: Request, _payload: dict[str, Any]) -> Response:
        # Single flight: a second click while a production job runs gets 409
        # instead of starting (and paying for) a second Auphonic production.
        return await run_in_threadpool(self._start_job, "produce", dashboard_jobs.run_produce_job)

    @_with_json_object
    async def handle_init(self, _request: Request, payload: dict[str, Any]) -> Response:
        episode_id = payload.get("episode_id")
        if not isinstance(episode_id, str) or not episode_id.strip():
            return JSONResponse({"error": "Missing episode_id"}, status_code=400)

        try:
            from podcast_pipeline.entrypoints.init import run_init

            await run_in_threadpool(
                self._locked_call,
                run_init,
                workspace=self.ctx.workspace,
                episode_id=episode_id,
                project_root=self.ctx.workspace.parent,
            )
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @_with_json_object
    async def handle_ingest(self, _request: Request, payload: dict[str, Any]) -> Response:
        reaper_dir = payload.get("reaper_media_dir")
        tracks_glob = payload.get("tracks_glob", "*.flac")
        if not isinstance(reaper_dir, str):
            return JSONResponse({"error": "Missing reaper_media_dir"}, status_code=400)

        try:
            from podcast_pipeline.entrypoints.ingest import run_ingest

            await run_in_threadpool(
                self._locked_call,
                run_ingest,
                workspace=self.ctx.workspace,
                reaper_media_dir=Path(reaper_dir),
                tracks_glob=tracks_glob,
            )
            return JSONResponse({"ok": True})
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @_with_json_object
    async def handle_transcribe(self, _request: Request, payload: dict[str, Any]) -> Response:
        mode = payload.get("mode", "draft")
        if not isinstance(mode, str):
            return JSONResponse({"error": "mode must be a string"}, status_code=400)

        return await run_in_threadpool(self._start_job, "transcribe", dashboard_jobs.run_transcribe_job, mode)

    def serve_jobs(self, _request: Request) -> Response:
        with self.ctx.lock:
            jobs = [
                {
                    "job_id": j.job_id,
                    "stage": j.stage,
                    "status": j.status,
                    "error": j.error,
                    "result": j.result,
                }
                for j in self.ctx.jobs.values()
            ]
            return JSONResponse(jobs)

    def serve_job(self, request: Request) -> Response:
        job_id = request.path_params["job_id"]
        with self.ctx.lock:
            job = self.ctx.jobs.get(job_id)
            if job is None:
                return JSONResponse({"error": f"Job {job_id} not found"}, status_code=404)
            snapshot = {
                "job_id": job.job_id,
                "stage": job.stage,
                "status": job.status,
                "progress": ([PROGRESS_TRUNCATED] if job.progress_start else [])
                + [entry.text for entry in job.progress],
                "error": job.error,
                "result": job.result,
            }
            return JSONResponse(snapshot)

    def _progress_snapshot(
        self, job: BackgroundJob, last_idx: int
    ) -> tuple[int, int, list[tuple[int, str]], str, str | None]:
        with self.ctx.lock:
            first_idx = job.progress_start
            if last_idx > first_idx + len(job.progress):
                last_idx = 0
            progress = [
                (first_idx + index + 1, entry.text)
                for index, entry in enumerate(job.progress)
                if first_idx + index + 1 > last_idx
            ]
            return last_idx, first_idx, progress, job.status, job.error

    async def serve_job_stream(self, request: Request) -> Response:
        job_id = request.path_params["job_id"]
        job = await run_in_threadpool(self._locked_call, self.ctx.jobs.get, job_id)
        if job is None:
            return PlainTextResponse("Job not found", status_code=404)

        async def event_generator() -> Any:
            try:
                last_idx = max(0, int(request.headers.get("last-event-id", "0")))
            except ValueError:
                last_idx = 0
            while True:
                if self.ctx.force_closing() or await request.is_disconnected():
                    break

                last_idx, first_idx, current_progress, status, error = await run_in_threadpool(
                    self._progress_snapshot, job, last_idx
                )

                if last_idx < first_idx:
                    payload = {"type": "progress", "message": PROGRESS_TRUNCATED}
                    yield f"id: {first_idx}\ndata: {json.dumps(payload)}\n\n"
                    last_idx = first_idx
                for entry_id, line in current_progress:
                    payload = {"type": "progress", "message": line}
                    yield f"id: {entry_id}\ndata: {json.dumps(payload)}\n\n"
                    last_idx = entry_id

                if status in ("completed", "failed"):
                    result_data: dict[str, Any] = {"type": "done", "status": status}
                    if error:
                        result_data["error"] = error
                    yield f"data: {json.dumps(result_data)}\n\n"
                    break

                await asyncio.sleep(0.5)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )

    def handle_done(self, _request: Request) -> Response:
        with self.ctx.lock:
            if self._shutdown_requested:
                return JSONResponse({"ok": True})
            running = next((job for job in self.ctx.jobs.values() if job.status == "running"), None)
            if running is not None:
                return JSONResponse(
                    {
                        "error": (
                            f"A {running.stage} job is still running. Wait for it to finish, then close the dashboard."
                        ),
                        "job_id": running.job_id,
                    },
                    status_code=409,
                )
            if self.on_done is not None:
                try:
                    _start_daemon_thread(self.on_done)
                except Exception:
                    return JSONResponse({"error": "Could not shut down dashboard. Try again."}, status_code=503)
            self._shutdown_requested = True
            return JSONResponse({"ok": True})


def _episode_metadata_error(_request: Request, exc: Exception) -> Response:
    return JSONResponse({"error": str(exc)}, status_code=400)


def _selected_artifact_error(_request: Request, exc: Exception) -> Response:
    return JSONResponse({"error": str(exc)}, status_code=422)


def _candidate_catalog_error(_request: Request, exc: Exception) -> Response:
    return JSONResponse({"error": str(exc)}, status_code=409)


def create_dashboard_app(
    *,
    ctx: DashboardContext,
    on_done: Callable[[], None] | None = None,
    port: int | None = None,
    session_token: str,
) -> Starlette:
    """Build the dashboard app.

    ``port`` is the port the server listens on; when given, requests whose
    ``Host`` header names another port are rejected. ``session_token`` is this
    run's secret: requests need its cookie (set by ``GET /?token=...``) or the
    ``X-Session-Token`` header.
    """
    api = _DashboardApi(ctx=ctx, on_done=on_done)

    routes = [
        Route("/", api.serve_html, methods=["GET"]),
        Route("/api/status", api.serve_status, methods=["GET"]),
        Route("/api/episode", api.serve_episode, methods=["GET"]),
        Route("/api/episode", api.handle_update_episode, methods=["POST"]),
        Route("/api/assets", api.serve_assets, methods=["GET"]),
        Route("/api/select", api.handle_select, methods=["POST"]),
        Route(
            "/api/assets/{asset_id:str}/candidates/{candidate_id:str}",
            api.handle_delete_candidate,
            methods=["DELETE"],
        ),
        Route("/api/assets/{asset_id:str}/notes", api.serve_asset_notes, methods=["GET"]),
        Route("/api/assets/{asset_id:str}/notes", api.handle_put_notes, methods=["PUT"]),
        Route("/api/assets/{asset_id:str}/notes", api.handle_delete_notes, methods=["DELETE"]),
        Route("/api/assets/{asset_id:str}/tags", api.serve_asset_tags, methods=["GET"]),
        Route("/api/assets/{asset_id:str}/tags", api.handle_put_tags, methods=["PUT"]),
        Route("/api/assets/{asset_id:str}/selection", api.handle_put_selection, methods=["PUT"]),
        Route("/api/assets/{asset_id:str}/regenerate", api.handle_regenerate, methods=["POST"]),
        Route("/api/assets/{asset_id:str}/refine", api.handle_refine, methods=["POST"]),
        Route("/api/draft", api.handle_draft, methods=["POST"]),
        Route("/api/draft/summarize", api.handle_draft_summarize, methods=["POST"]),
        Route("/api/draft/candidates", api.handle_draft_candidates, methods=["POST"]),
        Route("/api/review", api.handle_review, methods=["POST"]),
        Route("/api/produce/preview", api.handle_produce_preview, methods=["POST"]),
        Route("/api/produce", api.handle_produce, methods=["POST"]),
        Route("/api/init", api.handle_init, methods=["POST"]),
        Route("/api/ingest", api.handle_ingest, methods=["POST"]),
        Route("/api/transcribe", api.handle_transcribe, methods=["POST"]),
        Route("/api/jobs", api.serve_jobs, methods=["GET"]),
        Route("/api/jobs/{job_id:str}", api.serve_job, methods=["GET"]),
        Route("/api/jobs/{job_id:str}/stream", api.serve_job_stream, methods=["GET"]),
        Route("/api/done", api.handle_done, methods=["POST"]),
    ]

    return Starlette(
        routes=routes,
        exception_handlers={
            SelectedArtifactError: _selected_artifact_error,
            CandidateCatalogTooLarge: _candidate_catalog_error,
            EpisodeMetadataError: _episode_metadata_error,
        },
        middleware=[
            Middleware(
                _LocalRequestGuardMiddleware, expected_port=port, session_token=session_token, on_accepted=ctx.touch
            )
        ],
    )


def _run_uvicorn_server(server: uvicorn.Server, sock: socket.socket) -> None:
    """Close on SIGHUP the way uvicorn closes on SIGINT and SIGTERM.

    The handler of the CLI raises. Inside the event loop, that can lose a callback and hang the server.
    """
    on_hangup = signal.getsignal(signal.SIGHUP)
    if not callable(on_hangup):  # Ignored (nohup), or not started by the CLI.
        server.run(sockets=[sock])
        return
    hung_up = False

    def close(_number: int, _frame: FrameType | None) -> None:
        nonlocal hung_up
        hung_up = True
        # Nobody can press Ctrl-C again, so do not wait for an open page that follows a long production.
        server.should_exit = server.force_exit = True

    signal.signal(signal.SIGHUP, close)
    try:
        server.run(sockets=[sock])
    finally:
        signal.signal(signal.SIGHUP, on_hangup)
    if hung_up:
        signal.raise_signal(signal.SIGHUP)


def run_dashboard(*, workspace: Path) -> None:
    """Launch the pipeline dashboard web UI."""
    workspace = workspace.expanduser().resolve()
    if not workspace.exists():
        print(f"Workspace does not exist: {workspace}", file=sys.stderr)
        raise SystemExit(1)

    ctx = DashboardContext(workspace=workspace)
    with dashboard_jobs.serve_stderr(), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        host = str(sock.getsockname()[0])
        port = int(sock.getsockname()[1])
        session_token = new_session_token()
        url = session_url(f"http://{host}:{port}/", session_token)

        holder: dict[str, uvicorn.Server] = {}

        def request_shutdown() -> None:
            server = holder.get("server")
            if server is not None:
                server.should_exit = True

        app = create_dashboard_app(ctx=ctx, on_done=request_shutdown, port=port, session_token=session_token)
        config = uvicorn.Config(
            app=app,
            host=host,
            port=port,
            access_log=False,
            log_level="error",
        )
        server = uvicorn.Server(config=config)
        holder["server"] = server
        # Signals, the idle check and the Done button all set this flag before uvicorn waits for open job streams.
        ctx.closing = lambda: server.should_exit
        ctx.force_closing = lambda: server.force_exit

        closed = threading.Event()

        def close_when_idle() -> None:
            while not closed.wait(_IDLE_CHECK_SECONDS):
                if ctx.idle_seconds() >= _IDLE_TIMEOUT_SECONDS:
                    request_shutdown()
                    return

        _start_daemon_thread(close_when_idle)

        try:
            print(f"Dashboard: {url}", file=sys.stderr)
            with open_in_browser(url):
                _run_uvicorn_server(server, sock)
        finally:
            closed.set()
            server.should_exit = True
            dashboard_jobs.wait_for_stopped_jobs(ctx)

    print("Dashboard closed.", file=sys.stderr)
