"""Ending the pipeline from outside must not leave its transcriber running."""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from podcast_pipeline import dashboard_context
from podcast_pipeline.entrypoints import dashboard_web, produce
from podcast_pipeline.local_web_guard import SESSION_HEADER
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore
from tests.session_support import HANG_GUARD_SECONDS, IdleClock, launch_target

# Runs in a session of its own, like every transcriber, and needs a moment to stop its helpers.
_TRANSCRIBER = """#!{python}
import pathlib, signal, sys, time
root = pathlib.Path({root!r})
def stop(*_):
    time.sleep(0.3)
    (root / "stopped").touch()
    sys.exit(143)
signal.signal(signal.SIGTERM, stop)
(root / "started").touch()
time.sleep(300)
(root / "finished").touch()
"""

_DASHBOARD = """
import sys, time, webbrowser
from podcast_pipeline import local_web_guard
from podcast_pipeline.entrypoints import cli, dashboard_web, produce
local_web_guard._url_safe_controller = lambda: None
webbrowser.open = lambda *args, **kwargs: True
dashboard_web._IDLE_TIMEOUT_SECONDS = float(sys.argv.pop())
dashboard_web._IDLE_CHECK_SECONDS = 0.1
produce.run_produce = lambda **kwargs: time.sleep(600)
cli.main()
"""


def _transcriber(tmp_path: Path) -> Path:
    path = tmp_path / "bin" / "transcribe"
    path.parent.mkdir()
    path.write_text(_TRANSCRIBER.format(python=sys.executable, root=str(tmp_path)))
    path.chmod(0o755)
    return path


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "episode"
    EpisodeWorkspaceStore(workspace).write_episode_yaml(
        {"episode_id": "ep", "inputs": {"transcription_audio": "mix.wav"}}
    )
    (workspace / "mix.wav").write_bytes(b"audio")
    return workspace


def _wait_for(path: Path) -> None:
    deadline = time.monotonic() + HANG_GUARD_SECONDS
    while not path.exists():
        assert time.monotonic() < deadline, path
        time.sleep(0.02)


def _assert_stopped(tmp_path: Path, workspace: Path) -> None:
    assert (tmp_path / "stopped").exists()
    assert not list(workspace.rglob(".transcribe-*/"))


@pytest.mark.parametrize("sent", [["SIGTERM"], ["SIGHUP"], ["SIGHUP", "SIGHUP", "SIGTERM"]])
def test_terminated_transcribe_stops_the_transcriber(tmp_path: Path, sent: list[str]) -> None:
    workspace, command = _workspace(tmp_path), _transcriber(tmp_path)
    process = subprocess.Popen(
        [sys.executable, "-c", "from podcast_pipeline.entrypoints.cli import main; main()"]
        + ["transcribe", "--workspace", str(workspace), "--command", str(command)],
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for(tmp_path / "started")
        for name in sent:
            process.send_signal(getattr(signal, name))
            time.sleep(0.1)
        assert process.wait(timeout=HANG_GUARD_SECONDS) == 128 + getattr(signal, sent[0])
    finally:
        process.kill()
        process.wait()
    _assert_stopped(tmp_path, workspace)


def test_ignored_hangup_stays_ignored(tmp_path: Path) -> None:
    workspace, command = _workspace(tmp_path), _transcriber(tmp_path)
    script = (
        "import signal; signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"  # nohup
        "from podcast_pipeline.entrypoints.cli import main; main()"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, "transcribe", "--workspace", str(workspace), "--command", str(command)],
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for(tmp_path / "started")
        process.send_signal(signal.SIGHUP)
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0.5)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=HANG_GUARD_SECONDS) == 143
    finally:
        process.kill()
        process.wait()
    _assert_stopped(tmp_path, workspace)


class _Dashboard:
    def __init__(self, workspace: Path, *, bin_dir: Path, idle: str = "60") -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-c", _DASHBOARD, "dashboard", "--workspace", str(workspace), idle],
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        )
        assert self.process.stderr is not None
        match = re.search(r"127\.0\.0\.1:(\d+)/\?token=(\S+)", self.process.stderr.readline())
        assert match is not None
        self.headers = {SESSION_HEADER: match[2], "Content-Type": "application/json"}
        self.connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=HANG_GUARD_SECONDS)

    def start(self, stage: str, body: str) -> str:
        self.connection.request("POST", f"/api/{stage}", body=body, headers=self.headers)
        return str(json.load(self.connection.getresponse())["job_id"])

    def watch(self, job_id: str) -> None:
        """Follow the job like an open page; uvicorn waits for this response before it ends."""
        self.connection.request("GET", f"/api/jobs/{job_id}/stream", headers=self.headers)
        assert self.connection.getresponse().status == 200


@contextmanager
def _dashboard(workspace: Path, **kwargs: Any) -> Iterator[_Dashboard]:
    dashboard = _Dashboard(workspace, **kwargs)
    try:
        yield dashboard
    finally:
        dashboard.process.kill()
        dashboard.process.communicate()


@pytest.mark.parametrize("watched", [False, True])
@pytest.mark.parametrize("end", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_closing_dashboard_stops_the_transcriber(tmp_path: Path, end: str, watched: bool) -> None:
    workspace, command = _workspace(tmp_path), _transcriber(tmp_path)
    with _dashboard(workspace, bin_dir=command.parent) as dashboard:
        job_id = dashboard.start("transcribe", '{"mode": "draft"}')
        _wait_for(tmp_path / "started")
        if watched:
            dashboard.watch(job_id)
        else:
            dashboard.connection.close()
        dashboard.process.send_signal(getattr(signal, end))
        code = dashboard.process.wait(timeout=HANG_GUARD_SECONDS)
    assert code == {"SIGINT": 130, "SIGTERM": 143, "SIGHUP": 129}[end]
    _assert_stopped(tmp_path, workspace)


def test_closed_terminal_does_not_wait_for_a_watched_production(tmp_path: Path) -> None:
    with _dashboard(_workspace(tmp_path), bin_dir=tmp_path) as dashboard:
        dashboard.watch(dashboard.start("produce", "{}"))
        dashboard.process.send_signal(signal.SIGHUP)
        assert dashboard.process.wait(timeout=HANG_GUARD_SECONDS) == 129


def test_dashboard_closes_only_when_idle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened, producing, release = threading.Event(), threading.Event(), threading.Event()
    urls: list[str] = []
    clock = IdleClock(monkeypatch, dashboard_context, dashboard_context.DashboardContext)
    limit = dashboard_web._IDLE_TIMEOUT_SECONDS

    def browser(launch_uri: str) -> None:
        urls.append(launch_target(launch_uri))
        opened.set()

    def slow_produce(**kwargs: Any) -> None:
        producing.set()
        assert release.wait(HANG_GUARD_SECONDS)

    monkeypatch.setattr(webbrowser, "open", browser)
    monkeypatch.setattr(produce, "run_produce", slow_produce)
    monkeypatch.setattr(dashboard_web, "_IDLE_CHECK_SECONDS", 0.01)
    runner = threading.Thread(
        target=dashboard_web.run_dashboard, kwargs={"workspace": _workspace(tmp_path)}, daemon=True
    )
    runner.start()
    try:
        assert opened.wait(HANG_GUARD_SECONDS)
        base, _, token = urls[0].partition("?token=")
        headers = {SESSION_HEADER: token, "Content-Type": "application/json"}

        def job_status() -> str:
            with urllib.request.urlopen(urllib.request.Request(f"{base}api/jobs", headers=headers)) as response:
                return str(json.load(response)[0]["status"])

        for _ in range(2):  # An open page asks for the jobs every few seconds.
            clock.now += 0.9 * limit
            clock.assert_stays_open()
            with urllib.request.urlopen(urllib.request.Request(f"{base}api/jobs", headers=headers)) as response:
                assert response.read() == b"[]"
        urllib.request.urlopen(urllib.request.Request(f"{base}api/produce", data=b"{}", headers=headers)).close()
        assert producing.wait(HANG_GUARD_SECONDS)
        clock.now += 1.5 * limit
        clock.assert_stays_open()  # The running job keeps it open without a page.
        release.set()
        guard = time.monotonic() + HANG_GUARD_SECONDS
        while job_status() == "running":  # Until then, an idle check would take the moved clock for activity.
            assert time.monotonic() < guard
            time.sleep(0.005)
        assert runner.is_alive()
        clock.now += limit
        runner.join(HANG_GUARD_SECONDS)
        assert not runner.is_alive()
    finally:
        release.set()
        clock.now += 10 * limit
        runner.join(10)  # Only after a failure is it still running.


def test_unused_dashboard_closes(tmp_path: Path) -> None:
    with _dashboard(_workspace(tmp_path), bin_dir=tmp_path, idle="1") as dashboard:
        assert dashboard.process.wait(timeout=HANG_GUARD_SECONDS) == 0
