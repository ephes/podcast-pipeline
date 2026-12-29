"""Shared helpers for tests of the local web UIs and of CLI processes: session token, clocks and waits."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from podcast_pipeline import cli_process
from podcast_pipeline.local_web_guard import SESSION_HEADER

# Only ends a test that would hang. What a test checks must not depend on how long anything takes.
HANG_GUARD_SECONDS = 120.0
SESSION_TOKEN = "test-session-token-0123456789abcdef"
SESSION_HEADERS = {SESSION_HEADER: SESSION_TOKEN}


def time_out_once(monkeypatch: pytest.MonkeyPatch, ready: Callable[[], bool]) -> None:
    """Let ``run_cli_process`` look at its deadline only when the command is ready, however slowly it started."""
    wait_for_cli = cli_process._wait_for_cli

    def wait(*args: Any) -> None:
        guard = time.monotonic() + HANG_GUARD_SECONDS
        while not ready():
            assert time.monotonic() < guard, "the command did not get ready"
            time.sleep(0.005)
        wait_for_cli(*args)

    monkeypatch.setattr(cli_process, "_wait_for_cli", wait)


def assert_process_ends(pid: int) -> None:
    """Check that a process of a stopped group is gone. It must live longer than the guard on its own."""
    guard = time.monotonic() + HANG_GUARD_SECONDS
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        if time.monotonic() >= guard:
            os.kill(pid, 9)
            raise AssertionError("the helper process survived")
        time.sleep(0.005)


def launch_target(launch_uri: str) -> str:
    """Return the URL the browser was sent to: the forward target of a launch file, or the URL itself."""
    import html
    import re
    from pathlib import Path
    from urllib.parse import urlsplit
    from urllib.request import url2pathname

    parts = urlsplit(launch_uri)
    if parts.scheme == "http":  # macOS controller: the URL itself, handed over on stdin
        return launch_uri
    assert parts.scheme == "file", launch_uri
    page = Path(url2pathname(parts.path)).read_text(encoding="utf-8")
    match = re.search(r'http-equiv="refresh" content="0;url=([^"]+)"', page)
    assert match is not None, page
    return html.unescape(match.group(1))


class IdleClock:
    """The clock of a UI's idle check. It stands still until the test moves it, however slow the machine is."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, module: ModuleType, context_class: type[Any]) -> None:
        self.now = 0.0
        self._checks = 0
        idle_seconds = context_class.idle_seconds

        def counted(ctx: Any) -> float:
            self._checks += 1
            return float(idle_seconds(ctx))

        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: self.now))
        monkeypatch.setattr(context_class, "idle_seconds", counted)

    def assert_stays_open(self) -> None:
        """Wait until the UI has checked the current time and gone on: a closing UI checks no more."""
        # The first check may have read the clock before it was moved, and only a third one shows how the second ended.
        enough = self._checks + 3
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while self._checks < enough:
            assert time.monotonic() < deadline, "the UI closed"
            time.sleep(0.005)
