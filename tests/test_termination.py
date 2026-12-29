"""Ending the pipeline from outside must not leave its transcriber running."""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from podcast_pipeline.local_web_guard import SESSION_HEADER
from podcast_pipeline.workspace_store import EpisodeWorkspaceStore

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
time.sleep(20)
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
produce.run_produce = lambda **kwargs: time.sleep(60)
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
    deadline = time.monotonic() + 20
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
        assert process.wait(timeout=10) == 128 + getattr(signal, sent[0])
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
        assert process.wait(timeout=10) == 143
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
        self.connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=10)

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
        code = dashboard.process.wait(timeout=12)
    assert code == {"SIGINT": 130, "SIGTERM": 143, "SIGHUP": 129}[end]
    _assert_stopped(tmp_path, workspace)


def test_closed_terminal_does_not_wait_for_a_watched_production(tmp_path: Path) -> None:
    with _dashboard(_workspace(tmp_path), bin_dir=tmp_path) as dashboard:
        dashboard.watch(dashboard.start("produce", "{}"))
        dashboard.process.send_signal(signal.SIGHUP)
        assert dashboard.process.wait(timeout=10) == 129


def test_dashboard_closes_only_when_idle(tmp_path: Path) -> None:
    with _dashboard(_workspace(tmp_path), bin_dir=tmp_path, idle="1.5") as dashboard:
        for _ in range(6):  # An open page asks for the jobs every few seconds.
            time.sleep(0.5)
            dashboard.connection.request("GET", "/api/jobs", headers=dashboard.headers)
            assert dashboard.connection.getresponse().read() == b"[]"
        dashboard.connection.close()
        dashboard.start("produce", "{}")
        dashboard.connection.close()
        with pytest.raises(subprocess.TimeoutExpired):  # The running job keeps it open without a page.
            dashboard.process.wait(timeout=3)


def test_unused_dashboard_closes(tmp_path: Path) -> None:
    with _dashboard(_workspace(tmp_path), bin_dir=tmp_path, idle="1") as dashboard:
        assert dashboard.process.wait(timeout=10) == 0
