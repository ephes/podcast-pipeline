"""Storage barriers must not block the ASGI event loop."""

from __future__ import annotations

import asyncio
import io
import socket
import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from podcast_pipeline import dashboard_context
from podcast_pipeline.dashboard_context import DashboardContext
from podcast_pipeline.entrypoints import dashboard_jobs
from podcast_pipeline.entrypoints import dashboard_web as web
from tests.session_support import HANG_GUARD_SECONDS, SESSION_HEADERS, SESSION_TOKEN

# Shorter than the guard, so that a blocked event loop fails the check of the order and not the wait for the storage.
WATCHDOG_SECONDS = HANG_GUARD_SECONDS / 3


@pytest.mark.parametrize("exit_at", ["bind", "serve", "normal", "replacement"])
def test_dashboard_restores_owned_stderr_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_at: str
) -> None:
    original, replacement = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stderr", original)
    monkeypatch.setattr(web, "open_in_browser", lambda url: nullcontext())

    if exit_at == "bind":

        def fail_bind(sock: socket.socket, address: Any) -> None:
            raise OSError("synthetic bind failure")

        with monkeypatch.context() as bind_patch:
            bind_patch.setattr(socket.socket, "bind", fail_bind)
            with pytest.raises(OSError, match="synthetic bind failure"):
                web.run_dashboard(workspace=tmp_path)
    else:

        def serve(*args: Any) -> None:
            assert sys.stderr is not original
            if exit_at == "replacement":
                monkeypatch.setattr(sys, "stderr", replacement)
            if exit_at == "serve":
                raise RuntimeError("synthetic serve failure")

        monkeypatch.setattr(web, "_run_uvicorn_server", serve)
        if exit_at == "serve":
            with pytest.raises(RuntimeError, match="synthetic serve failure"):
                web.run_dashboard(workspace=tmp_path)
        else:
            web.run_dashboard(workspace=tmp_path)

    assert sys.stderr is (replacement if exit_at == "replacement" else original)
    assert not original.closed
    original.close()

    next_stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", next_stderr)
    monkeypatch.setattr(web, "_run_uvicorn_server", lambda *args: print("unrelated", file=sys.stderr))
    web.run_dashboard(workspace=tmp_path)
    assert "\nunrelated\n" in next_stderr.getvalue()
    assert sys.stderr is next_stderr


def test_job_stderr_capture_ends_when_dashboard_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from podcast_pipeline.entrypoints import transcribe

    ctx = DashboardContext(workspace=tmp_path)
    capturing, resume, finished = threading.Event(), threading.Event(), threading.Event()
    original, next_stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stderr", original)
    monkeypatch.setattr(web, "open_in_browser", lambda url: nullcontext())

    def transcribe_job(**kwargs: Any) -> None:
        print("while serving", file=sys.stderr)
        capturing.set()
        assert resume.wait(HANG_GUARD_SECONDS)
        print("after restart", file=sys.stderr)

    monkeypatch.setattr(transcribe, "run_transcribe", transcribe_job)
    api = web._DashboardApi(ctx=ctx, on_done=None)

    def run_job(ctx: DashboardContext, job: Any) -> None:
        try:
            dashboard_jobs.run_transcribe_job(ctx, job, "draft")
        finally:
            finished.set()

    def first_serve(*args: Any) -> None:
        assert api._start_job("transcribe", run_job).status_code == 200
        assert capturing.wait(HANG_GUARD_SECONDS)

    def second_serve(*args: Any) -> None:
        resume.set()
        assert finished.wait(HANG_GUARD_SECONDS)

    try:
        monkeypatch.setattr(web, "_run_uvicorn_server", first_serve)
        web.run_dashboard(workspace=tmp_path)
        monkeypatch.setattr(sys, "stderr", next_stderr)
        monkeypatch.setattr(web, "_run_uvicorn_server", second_serve)
        web.run_dashboard(workspace=tmp_path)
    finally:
        resume.set()
        if ctx.jobs:
            assert finished.wait(HANG_GUARD_SECONDS)

    job = next(iter(ctx.jobs.values()))
    assert [entry.text for entry in job.progress] == ["while serving"]
    assert "\nafter restart\n" in next_stderr.getvalue()
    assert job.status == "completed"


@pytest.mark.parametrize(
    ("method", "path", "operation", "result"),
    [
        ("GET", "/api/status", "_status_snapshot", {"episode_id": "synthetic"}),
        ("GET", "/api/assets", "get_assets_json", []),
        ("POST", "/api/episode", "update_episode", None),
    ],
)
def test_slow_storage_allows_other_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, path: str, operation: str, result: Any
) -> None:
    ctx = DashboardContext(workspace=tmp_path)
    entered, release, shutdown = threading.Event(), threading.Event(), threading.Event()

    def slow(*args: Any) -> Any:
        assert ctx.lock.locked() == (operation != "_status_snapshot")
        entered.set()
        assert release.wait(HANG_GUARD_SECONDS)
        return result

    monkeypatch.setattr(ctx, operation, slow)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=web.create_dashboard_app(ctx=ctx, on_done=shutdown.set, session_token=SESSION_TOKEN)
            ),
            base_url="http://127.0.0.1",
            headers=SESSION_HEADERS,
        ) as client:
            # A blocked event loop gets no answer until this watchdog releases the storage.
            watchdog = threading.Timer(WATCHDOG_SECONDS, release.set)
            watchdog.start()
            pending = asyncio.create_task(client.request(method, path, json={"episode_id": "synthetic"}))
            done = None
            try:
                assert await asyncio.to_thread(entered.wait, HANG_GUARD_SECONDS)
                done = asyncio.create_task(client.post("/api/done", json={}))
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(client.get("/api/status"), 0.05)
                assert (await client.get("/")).status_code == 200
                if operation == "_status_snapshot":
                    assert (await done).status_code == 200
                else:
                    assert not done.done()
                    assert not shutdown.is_set()
                assert not release.is_set()
            finally:
                release.set()
                watchdog.cancel()
                response = await pending
                if done is not None:
                    assert (await done).status_code == 200
                watchdog.join()
            assert response.status_code == 200
            assert response.json() == (result if method == "GET" else {"ok": True})
            assert await asyncio.to_thread(shutdown.wait, HANG_GUARD_SECONDS)

    asyncio.run(exercise())


def test_status_waits_for_publication_without_blocking_job_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = DashboardContext(workspace=tmp_path)
    api = web._DashboardApi(ctx=ctx, on_done=None)
    publication_lock = ctx.store.publication_lock
    waiting = threading.Event()

    @contextmanager
    def observed_publication_lock() -> Iterator[None]:
        waiting.set()
        with publication_lock():
            yield

    monkeypatch.setattr(ctx.store, "publication_lock", observed_publication_lock)
    with ThreadPoolExecutor() as pool:
        with publication_lock():
            pending = pool.submit(api.serve_status, Request({"type": "http"}))
            assert waiting.wait(HANG_GUARD_SECONDS)
            assert ctx.lock.acquire(timeout=HANG_GUARD_SECONDS), "status blocks publishers from reporting progress"
            ctx.lock.release()
            assert not pending.done()
        assert pending.result(timeout=HANG_GUARD_SECONDS).status_code == 200


@pytest.mark.parametrize("path", ["/api/status", "/api/jobs", "/api/produce", "/api/jobs/test/stream"])
def test_worker_held_lock_keeps_event_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(web, "_start_daemon_thread", lambda *args: None)
    ctx = DashboardContext(workspace=tmp_path)
    job = ctx.create_job("test")
    ctx.finish_job(job, "completed")
    path = path.replace("/test/", f"/{job.job_id}/")
    release, entered = threading.Event(), threading.Event()

    def hold() -> None:
        with ctx.lock:
            entered.set()
            release.wait(HANG_GUARD_SECONDS)

    worker = threading.Thread(target=hold)
    worker.start()
    assert entered.wait(HANG_GUARD_SECONDS)

    async def exercise() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=web.create_dashboard_app(ctx=ctx, session_token=SESSION_TOKEN)),
            base_url="http://127.0.0.1",
            headers=SESSION_HEADERS,
        ) as client:
            watchdog = threading.Timer(WATCHDOG_SECONDS, release.set)
            watchdog.start()
            pending = asyncio.create_task(client.post(path, json={}) if path == "/api/produce" else client.get(path))
            try:
                await asyncio.sleep(0.05)
                assert (await client.get("/")).status_code == 200
                assert not release.is_set()
                assert not pending.done()
            finally:
                release.set()
                watchdog.cancel()
                assert (await pending).status_code == 200
                watchdog.join()

    try:
        asyncio.run(exercise())
    finally:
        release.set()
        worker.join(HANG_GUARD_SECONDS)
    assert not worker.is_alive()


def test_sse_poll_waits_for_lock_off_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.responses import StreamingResponse

    ctx = DashboardContext(workspace=tmp_path)
    job = ctx.create_job("synthetic")
    dashboard_jobs.ProgressCapture(ctx, job).write("first")
    api = web._DashboardApi(ctx=ctx, on_done=None)

    async def exercise() -> None:
        async def receive() -> dict[str, Any]:
            await asyncio.sleep(60)
            return {"type": "http.disconnect"}

        request = Request({"type": "http", "headers": [], "path_params": {"job_id": job.job_id}}, receive)
        response = await api.serve_job_stream(request)
        assert isinstance(response, StreamingResponse)
        iterator = response.body_iterator.__aiter__()
        assert "first" in str(await anext(iterator))
        entered, release, polling = threading.Event(), threading.Event(), threading.Event()
        snapshot = api._progress_snapshot

        def observed_snapshot(*args: Any) -> Any:
            polling.set()
            return snapshot(*args)

        monkeypatch.setattr(api, "_progress_snapshot", observed_snapshot)

        def finish() -> None:
            last = dashboard_context.ProgressEntry.from_text("last")
            assert last is not None
            with ctx.lock:
                entered.set()
                release.wait(HANG_GUARD_SECONDS)
                job.append_progress(last)
                ctx.finish_job(job, "completed")

        worker = threading.Thread(target=finish)
        worker.start()
        assert await asyncio.to_thread(entered.wait, HANG_GUARD_SECONDS)
        watchdog = threading.Timer(WATCHDOG_SECONDS, release.set)
        watchdog.start()
        pending = asyncio.ensure_future(anext(iterator))
        try:
            # Inspect the stream while its next snapshot waits for the lock.
            assert await asyncio.to_thread(polling.wait, HANG_GUARD_SECONDS)
            await asyncio.sleep(0.05)
            assert not pending.done()
            assert not release.is_set()
        finally:
            release.set()
            watchdog.cancel()
            final = await pending
            worker.join(HANG_GUARD_SECONDS)
            watchdog.join()
        assert "last" in str(final)
        assert "completed" in "".join([str(chunk) async for chunk in iterator])
        assert not worker.is_alive()

    asyncio.run(exercise())
