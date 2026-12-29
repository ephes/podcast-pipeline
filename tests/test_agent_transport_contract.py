from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from podcast_pipeline import agent_runners, cli_process
from podcast_pipeline.agent_cli_config import AgentCliConfig
from tests.session_support import HANG_GUARD_SECONDS, assert_process_ends, time_out_once


def run(script: str, text: str = "") -> subprocess.CompletedProcess[str]:
    return cli_process.run_cli_process(
        [sys.executable, "-c", script], input=text, cwd=None, timeout=HANG_GUARD_SECONDS
    )


def test_early_stdin_close_refuses_success() -> None:
    with pytest.raises(cli_process.AgentRunnerError, match="stdin"):
        run("import os; os.close(0); print('{\"done\": true}')", "x" * 1_000_000)


def test_agent_that_fails_before_reading_a_large_prompt_reports_its_exit_code() -> None:
    config = AgentCliConfig(role="drafter", command=sys.executable, args=("-c", "raise SystemExit(2)"))
    with pytest.raises(cli_process.AgentRunnerError, match="Drafter CLI failed with exit code 2"):
        agent_runners.run_agent_cli(
            config=config, prompt_text="x" * 200_000, cwd=None, timeout_seconds=HANG_GUARD_SECONDS, label="Drafter"
        )


def test_agent_that_refuses_the_prompt_and_keeps_running_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_process, "CLI_TERMINATE_SECONDS", 0.3)
    started = time.monotonic()
    with pytest.raises(cli_process.AgentRunnerError, match="stdin delivery failed"):
        cli_process.run_cli_process(
            [sys.executable, "-c", "import os, time; os.close(0); time.sleep(30)"],
            input="x" * 1_000_000,
            cwd=None,
            timeout=20,
        )
    assert time.monotonic() - started < 10


def test_surrogate_input_never_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("must admit encoding before launch")

    monkeypatch.setattr(cli_process.subprocess, "Popen", forbidden)
    with pytest.raises(cli_process.AgentRunnerError, match="input"):
        run("", "\ud800")


def test_large_complete_prompt() -> None:
    text = "Grüße" * 100_000
    assert run("import sys; sys.stdout.write(sys.stdin.read())", text).stdout == text


def test_success_retires_redirected_descendant() -> None:
    script = (
        "import subprocess,sys; "
        "helper = subprocess.Popen(['sleep', '600'], stdin=subprocess.DEVNULL, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); print(helper.pid)"
    )
    result = run(script)
    assert result.returncode == 0
    assert_process_ends(int(result.stdout))


def test_group_signal_precedes_reap(monkeypatch: pytest.MonkeyPatch) -> None:
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    real_killpg = os.killpg
    signaled = False

    def signal_owned(pid: int, sig: int) -> None:
        nonlocal signaled
        assert process.returncode is None
        assert cli_process._observe_cli_exit(pid, block=True).si_pid == pid
        signaled = True
        real_killpg(pid, sig)

    monkeypatch.setattr(cli_process.os, "killpg", signal_owned)
    cli_process._kill_process_group(process)
    assert signaled
    assert process.returncode is not None


def test_thread_construction_failure_reaps_child_and_closes_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    real_popen = subprocess.Popen
    real_thread = cli_process.threading.Thread
    children: list[subprocess.Popen[bytes]] = []
    threads: list[cli_process.threading.Thread] = []

    def spawn(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        child = real_popen(*args, **kwargs)
        children.append(child)
        return child

    def construct_thread(**kwargs: Any) -> cli_process.threading.Thread:
        if threads:
            raise RuntimeError("synthetic thread construction failure")
        thread = real_thread(**kwargs)
        threads.append(thread)
        return thread

    monkeypatch.setattr(cli_process.subprocess, "Popen", spawn)
    monkeypatch.setattr(cli_process.threading, "Thread", construct_thread)
    try:
        with pytest.raises(RuntimeError, match="synthetic thread construction failure"):
            run("import time; time.sleep(10)")
        (child,) = children
        assert child.returncode is not None
        assert child.stdin is not None and child.stdin.closed
        assert child.stdout is not None and child.stdout.closed
        assert child.stderr is not None and child.stderr.closed
        assert threads[0].ident is None
    finally:
        for child in children:
            if child.returncode is None:
                child.kill()
                child.wait(HANG_GUARD_SECONDS)
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()


def test_cleanup_is_finite_and_preserves_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    class Process:
        pid = 1234
        returncode = None
        stdin = io.BytesIO()
        stdout = io.BytesIO()
        stderr = io.BytesIO()
        waited = False

        def kill(self) -> None:
            raise OSError("private signal failure")

        def wait(self, timeout: float | None = None) -> int:
            self.waited = True
            assert timeout is not None and 0 < timeout <= 2
            raise subprocess.TimeoutExpired("private wait", timeout)

    process = Process()
    monkeypatch.setattr(cli_process.subprocess, "Popen", lambda *a, **kw: process)

    def timeout(*args: Any) -> None:
        raise subprocess.TimeoutExpired("synthetic", 3)

    def failed_signal(*args: Any) -> None:
        raise PermissionError("private signal failure")

    monkeypatch.setattr(cli_process, "_wait_for_cli", timeout)
    monkeypatch.setattr(cli_process.os, "waitid", lambda *args: None)
    monkeypatch.setattr(cli_process.os, "killpg", failed_signal)
    with pytest.raises(subprocess.TimeoutExpired, match="synthetic") as caught:
        run("")
    assert process.waited
    assert any("cleanup uncertain" in note for note in caught.value.__notes__)
    assert process.stdout.closed and process.stderr.closed and process.stdin.closed


def test_lost_ownership_never_signals(monkeypatch: pytest.MonkeyPatch) -> None:
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    process.wait(HANG_GUARD_SECONDS)

    def forbidden(*args: Any) -> None:
        pytest.fail("cannot signal after reaping the reserved leader")

    monkeypatch.setattr(cli_process.os, "killpg", forbidden)
    with pytest.raises(cli_process.AgentRunnerError, match="ownership"):
        cli_process._kill_process_group(process)


def test_missing_waitid_refuses_before_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("must not launch without waitid supervision")

    monkeypatch.delattr(cli_process.os, "waitid", raising=False)
    monkeypatch.setattr(cli_process.subprocess, "Popen", forbidden)
    with pytest.raises(cli_process.AgentRunnerError, match=r"Python 3\.13\+ on macOS"):
        run("")


def test_protocol_stdout_requires_exact_utf8() -> None:
    with pytest.raises(cli_process.AgentRunnerError, match="UTF-8"):
        run('import os; os.write(1, b\'{"content":"\\xff"}\')')


def test_invalid_stdout_preserves_nonzero_agent_exit() -> None:
    config = AgentCliConfig(
        role="drafter",
        command=sys.executable,
        args=("-c", 'import os, sys; sys.stdin.read(); os.write(1, b"synthetic \\xff"); sys.exit(73)'),
    )

    with pytest.raises(cli_process.AgentRunnerError, match=r"Drafter CLI failed with exit code 73;") as caught:
        agent_runners.run_agent_cli(
            config=config, prompt_text="synthetic", cwd=None, timeout_seconds=HANG_GUARD_SECONDS, label="Drafter"
        )
    assert "synthetic" not in str(caught.value)


def test_non_protocol_stdout_keeps_replacement_decoding() -> None:
    result = cli_process.run_cli_process(
        [sys.executable, "-c", 'import os; os.write(1, b"progress \\xff done")'],
        input="",
        cwd=None,
        timeout=HANG_GUARD_SECONDS,
        strict_stdout=False,
    )
    assert result.returncode == 0
    assert result.stdout == "progress \ufffd done"


def test_split_multibyte_stdout_is_preserved() -> None:
    assert run('import os; os.write(1,b"\\xc3"); os.write(1,b"\\xbc")').stdout == "ü"


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin libproc membership contract")
def test_darwin_permission_fallback_refuses_descendants() -> None:
    script = (
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);print('ready',flush=True);time.sleep(60)"
    )
    process = subprocess.Popen([sys.executable, "-c", script], start_new_session=True, stdout=subprocess.PIPE)
    assert process.stdout is not None
    try:
        assert process.stdout.readline() == b"ready\n"
        os.kill(process.pid, 9)
        cli_process._observe_cli_exit(process.pid, block=True)
        assert not cli_process._darwin_leader_only(process.pid)
    finally:
        cli_process._kill_process_group(process)
        process.stdout.close()


def test_interruption_retains_primary_and_cleans(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_process, "_wait_for_cli", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run("import time; time.sleep(10)")


def test_pipe_failure_cannot_race_success(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from types import SimpleNamespace

    failures: list[BaseException] = []
    done = [threading.Event() for _ in range(3)]
    for event in done:
        event.set()

    def observe(*args: Any) -> object:
        failures.append(cli_process.AgentRunnerError("CLI stdin delivery failed"))
        return object()

    monkeypatch.setattr(cli_process.os, "waitid", observe)
    process: Any = SimpleNamespace(pid=1234)
    with pytest.raises(cli_process.AgentRunnerError, match="stdin"):
        cli_process._wait_for_cli(process, failures, done, ["synthetic"], 1, time.monotonic() + 1)


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin libproc membership contract")
def test_darwin_permission_fallback_requires_exited_leader() -> None:
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
    try:
        assert not cli_process._darwin_leader_only(process.pid)
    finally:
        cli_process._kill_process_group(process)


def test_external_reap_revokes_group_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    _, status = os.waitpid(process.pid, 0)

    def forbidden(*args: Any) -> None:
        pytest.fail("external reap revoked group ownership")

    monkeypatch.setattr(cli_process.os, "killpg", forbidden)
    try:
        with pytest.raises(cli_process.AgentRunnerError, match="ownership"):
            cli_process._kill_process_group(process)
    finally:
        process.returncode = os.waitstatus_to_exitcode(status)


@pytest.mark.parametrize("role", ["creator", "reviewer"])
@pytest.mark.parametrize("output", [b'{"content":"\xff"}', b'{"done":false,"done":true}'])
def test_invalid_protocol_never_publishes(tmp_path: Path, role: str, output: bytes) -> None:
    from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout

    config = AgentCliConfig(role=role, command=sys.executable, args=("-c", f"import os; os.write(1,{output!r})"))
    cls = agent_runners.CodexCliCreatorRunner if role == "creator" else agent_runners.ClaudeCodeReviewerRunner
    runner = cls(layout=EpisodeWorkspaceLayout(root=tmp_path), config=config)
    with pytest.raises(cli_process.AgentRunnerError):
        runner.run_prompt(prompt_text="synthetic", asset_id="description", iteration=1)
    assert not list(tmp_path.rglob("*.json"))


def test_feeder_close_failure_is_reported_and_settled() -> None:
    import threading
    from typing import BinaryIO, cast

    class BrokenClose:
        def close(self) -> None:
            raise RuntimeError("synthetic private close detail")

    failures: list[BaseException] = []
    done = threading.Event()
    cli_process._feed_cli_pipe(cast(BinaryIO, BrokenClose()), b"", failures, done)
    assert done.is_set()
    assert len(failures) == 1 and "stdin close" in str(failures[0])


_CLEANUP_ON_SIGTERM = """
import pathlib, signal, sys, time
def stop(*_):
    time.sleep(0.2)
    pathlib.Path(sys.argv[1]).touch()
    sys.exit(143)
signal.signal(signal.SIGTERM, stop)
pathlib.Path(sys.argv[2]).touch()
time.sleep(30)
"""


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("reason", ["timeout", "interrupt"])
def test_stopped_cli_may_clean_up_before_it_is_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrapped: bool, reason: str
) -> None:
    """Whisper runs in a session of its own, so only the transcriber can stop it."""
    cleaned, ready = tmp_path / "cleaned", tmp_path / "ready"
    command = [sys.executable, "-c", _CLEANUP_ON_SIGTERM, str(cleaned), str(ready)]
    if wrapped:
        # The wrapper dies at once; the tool behind it still gets its time.
        command = [sys.executable, "-c", "import subprocess, sys; subprocess.run(sys.argv[1:])", *command]

    def stop_once_ready(*args: Any) -> None:
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while not ready.exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        raise KeyboardInterrupt if reason == "interrupt" else subprocess.TimeoutExpired(command, 1)

    monkeypatch.setattr(cli_process, "_wait_for_cli", stop_once_ready)
    with pytest.raises((KeyboardInterrupt, subprocess.TimeoutExpired)) as caught:
        cli_process.run_cli_process(command, input="", cwd=None, timeout=1)
    assert cleaned.exists()
    assert not getattr(caught.value, "__notes__", [])


@pytest.mark.parametrize("second_interrupt", [False, True])
def test_cli_ignoring_sigterm_is_killed_after_the_grace_period(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_interrupt: bool
) -> None:
    # The second interrupt ends a grace period that would outlast the command itself.
    monkeypatch.setattr(cli_process, "CLI_TERMINATE_SECONDS", 3600.0 if second_interrupt else 0.3)
    signals: list[int] = []
    running: list[bool] = []
    real_killpg = os.killpg

    def record(pid: int, sig: int) -> None:
        signals.append(sig)
        running.append(cli_process._observe_cli_exit(pid) is None)
        real_killpg(pid, sig)
        if second_interrupt and sig == signal.SIGTERM:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli_process.os, "killpg", record)
    ready = tmp_path / "ready"
    script = (
        "import pathlib, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pathlib.Path(sys.argv[1]).touch(); time.sleep(60)"
    )
    time_out_once(monkeypatch, ready.exists)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        cli_process.run_cli_process([sys.executable, "-c", script, str(ready)], input="", cwd=None, timeout=0.1)
    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert running == [True, True]
    assert caught.value.timeout == 0.1
    assert not getattr(caught.value, "__notes__", [])


def test_finished_cli_is_not_asked_to_terminate(monkeypatch: pytest.MonkeyPatch) -> None:
    signals: list[int] = []
    real_killpg = os.killpg

    def record(pid: int, sig: int) -> None:
        signals.append(sig)
        real_killpg(pid, sig)

    monkeypatch.setattr(cli_process.os, "killpg", record)
    assert run("print('{}')").returncode == 0
    assert signals == [signal.SIGKILL]


def test_tool_behind_a_wrapper_may_clean_up_after_too_much_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader hits the limit while the pipe is still open; that must not count as the end of the tool."""
    monkeypatch.setattr(cli_process, "CLI_STDOUT_LIMIT", 4096)
    cleaned = tmp_path / "cleaned"
    tool = _CLEANUP_ON_SIGTERM.replace("time.sleep(30)", "print('x' * 1_000_000, flush=True); time.sleep(30)")
    wrapper = "import subprocess, sys; subprocess.run(sys.argv[1:], stderr=subprocess.DEVNULL)"
    command = [sys.executable, "-c", wrapper, sys.executable, "-c", tool, str(cleaned), str(tmp_path / "ready")]
    with pytest.raises(cli_process.AgentRunnerError, match="stdout exceeded 4096 byte limit"):
        cli_process.run_cli_process(command, input="", cwd=None, timeout=HANG_GUARD_SECONDS)
    assert cleaned.exists()


def test_calls_of_a_closing_program_stop_and_do_not_start(tmp_path: Path) -> None:
    cleaned, ready = tmp_path / "cleaned", tmp_path / "ready"
    command = [sys.executable, "-c", _CLEANUP_ON_SIGTERM, str(cleaned), str(ready)]
    with cli_process.stop_cli_calls_when(ready.exists):
        with pytest.raises(cli_process.AgentRunnerError, match="program is closing"):
            cli_process.run_cli_process(command, input="", cwd=None, timeout=HANG_GUARD_SECONDS)
        assert cleaned.exists()
        cleaned.unlink()
        with pytest.raises(cli_process.AgentRunnerError, match="program is closing"):
            cli_process.run_cli_process(command, input="", cwd=None, timeout=HANG_GUARD_SECONDS)
    assert not cleaned.exists()
    assert run("print('{}')").returncode == 0
