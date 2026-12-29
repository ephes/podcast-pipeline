"""Run one agent or tool CLI with bounded pipes, a deadline and an owned process group."""

from __future__ import annotations

import ctypes
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, BinaryIO


class AgentRunnerError(RuntimeError):
    pass


class _StdinDeliveryError(AgentRunnerError):
    """The command did not read its whole input. Its exit code, if it failed, says more."""


CLI_STDOUT_LIMIT = 8 * 1024 * 1024
CLI_STDERR_LIMIT = 1024 * 1024
CLI_INPUT_LIMIT = 1024 * 1024
CLI_DIAGNOSTIC_LIMIT = 4096
CLI_CLEANUP_SECONDS = 1.0
CLI_TERMINATE_SECONDS = 5.0
_WAITID_REQUIRED = "CLI supervision requires os.waitid with WNOWAIT (Python 3.13+ on macOS)"
_stop_requested: ContextVar[Callable[[], bool] | None] = ContextVar("stop_requested", default=None)


@contextmanager
def stop_cli_calls_when(requested: Callable[[], bool]) -> Iterator[None]:
    """Let another thread stop this thread's CLI calls: they fail as soon as ``requested`` returns true.

    Signals only interrupt the main thread; a call in a worker thread needs this to be stopped early.
    """
    token = _stop_requested.set(requested)
    try:
        yield
    finally:
        _stop_requested.reset(token)


def _check_not_stopped() -> None:
    requested = _stop_requested.get()
    if requested is not None and requested():
        raise AgentRunnerError("CLI stopped because the program is closing")


def encode_cli_input(text: str) -> bytes:
    try:
        if len(text) > CLI_INPUT_LIMIT:
            raise AgentRunnerError("CLI input exceeds the 1 MiB byte limit")
        encoded = text.encode("utf-8")
    except UnicodeError:
        raise AgentRunnerError("CLI input must be UTF-8") from None
    if len(encoded) > CLI_INPUT_LIMIT:
        raise AgentRunnerError("CLI input exceeds the 1 MiB byte limit")
    return encoded


def run_cli_process(
    command: list[str],
    *,
    input: str,
    cwd: str | None,
    timeout: float,
    env: dict[str, str] | None = None,
    strict_stdout: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Admit stdin, drain bounded pipes, and retire the owned group on every outcome.

    A command stopped early (deadline, output limit, interrupt, ``stop_cli_calls_when``) gets
    SIGTERM and a few seconds to clean up before SIGKILL.

    ``strict_stdout`` rejects malformed UTF-8 after a successful exit. Nonzero exits
    and callers that pass ``strict_stdout=False`` use replacement decoding.
    """
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("process timeout must be finite and positive")
    encoded_input = encode_cli_input(input)
    if not callable(getattr(os, "waitid", None)):
        raise AgentRunnerError(_WAITID_REQUIRED)
    _check_not_stopped()
    deadline = time.monotonic() + timeout
    threads: list[threading.Thread] = []
    primary: BaseException | None = None
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
        start_new_session=True,
        bufsize=0,
    )
    try:
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        buffers = [bytearray(), bytearray()]
        failures: list[BaseException] = []
        done = [threading.Event(), threading.Event(), threading.Event()]
        threads.append(
            threading.Thread(
                target=_drain_cli_pipe,
                args=(process.stdout, buffers[0], failures, done[0], CLI_STDOUT_LIMIT, "stdout"),
                daemon=True,
            )
        )
        threads.append(
            threading.Thread(
                target=_drain_cli_pipe,
                args=(process.stderr, buffers[1], failures, done[1], CLI_STDERR_LIMIT, "stderr"),
                daemon=True,
            )
        )
        threads.append(
            threading.Thread(
                target=_feed_cli_pipe,
                args=(process.stdin, encoded_input, failures, done[2]),
                daemon=True,
            )
        )
        for thread in threads:
            thread.start()
        _wait_for_cli(process, failures, done, command, timeout, deadline)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            _cleanup_cli(process, threads, terminate=primary is not None)
        except BaseException:
            if primary is None:
                raise AgentRunnerError("CLI cleanup uncertain; check owned processes before retrying") from None
            primary.add_note("CLI cleanup uncertain; check owned processes before retrying")
    if not strict_stdout or process.returncode != 0:
        stdout = buffers[0].decode("utf-8", errors="replace")
    else:
        try:
            stdout = buffers[0].decode("utf-8")
        except UnicodeError:
            raise AgentRunnerError("CLI stdout must be valid UTF-8") from None
    return subprocess.CompletedProcess(command, process.returncode, stdout, buffers[1].decode(errors="replace"))


def _cleanup_cli(process: subprocess.Popen[bytes], threads: list[threading.Thread], *, terminate: bool) -> None:
    uncertain = False
    if terminate:
        try:
            _terminate_process_group(process, threads)
        except BaseException:
            pass  # A second Ctrl-C only shortens the wait: the caller already raises, and SIGKILL follows.
    try:
        _kill_process_group(process)
    except BaseException:
        uncertain = True
    for pipe in (process.stdin, process.stdout, process.stderr):
        try:
            if pipe is not None:
                pipe.close()
        except BaseException:
            uncertain = True
    for thread in threads:
        if thread.ident is not None:
            thread.join(timeout=0.05)
    if uncertain:
        raise AgentRunnerError("CLI cleanup uncertain")


def _drain_cli_pipe(
    pipe: BinaryIO,
    buffer: bytearray,
    failures: list[BaseException],
    done: threading.Event,
    limit: int,
    label: str,
) -> None:
    try:
        while chunk := pipe.read(65536):
            if done.is_set():
                continue
            if len(buffer) + len(chunk) > limit:
                failures.append(AgentRunnerError(f"CLI {label} exceeded {limit} byte limit"))
                done.set()  # Discard the rest: the command must not block on it while it cleans up.
                continue
            buffer.extend(chunk)
    except BaseException:
        failures.append(AgentRunnerError(f"CLI {label} read failed"))
    finally:
        done.set()


def _feed_cli_pipe(pipe: BinaryIO, data: bytes, failures: list[BaseException], done: threading.Event) -> None:
    try:
        remaining = memoryview(data)
        while remaining:
            written = pipe.write(remaining)
            if written is None or written <= 0:
                raise OSError("stdin write made no progress")
            remaining = remaining[written:]
    except BaseException:
        failures.append(_StdinDeliveryError("CLI stdin delivery failed"))
    finally:
        try:
            pipe.close()
        except BaseException:
            failures.append(AgentRunnerError("CLI stdin close failed"))
        done.set()


def _observe_cli_exit(pid: int, *, block: bool = False) -> Any:
    # Typeshed omits waitid on Darwin even where the interpreter provides it.
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        raise AgentRunnerError(_WAITID_REQUIRED)
    flags = os.WEXITED | os.WNOWAIT
    if not block:
        flags |= os.WNOHANG
    return waitid(os.P_PID, pid, flags)


def _undelivered_input(failures: list[BaseException]) -> _StdinDeliveryError | None:
    """Return the failure to deliver stdin, if any. Every other failure is raised at once."""
    undelivered = None
    for failure in list(failures):
        if not isinstance(failure, _StdinDeliveryError):
            raise failure
        undelivered = failure
    return undelivered


def _wait_for_cli(
    process: subprocess.Popen[bytes],
    failures: list[BaseException],
    done: list[threading.Event],
    command: list[str],
    timeout: float,
    deadline: float,
) -> None:
    undelivered_until: float | None = None
    while True:
        undelivered = _undelivered_input(failures)
        if undelivered is not None:
            # Usually the command is just exiting with an error, for example over a wrong option.
            undelivered_until = undelivered_until or time.monotonic() + CLI_TERMINATE_SECONDS
            if time.monotonic() >= undelivered_until:
                raise undelivered
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(command, timeout)
        # WNOWAIT reserves the leader identity until the entire group is retired.
        exited = _observe_cli_exit(process.pid)
        if exited is not None and all(event.is_set() for event in done):
            undelivered = _undelivered_input(failures)
            if undelivered is not None and exited.si_status == 0:
                raise undelivered
            return
        _check_not_stopped()
        time.sleep(min(0.01, remaining))


def _require_process_ownership(process: subprocess.Popen[bytes]) -> None:
    if process.returncode is not None:
        raise AgentRunnerError("CLI process ownership lost before retirement")
    try:
        _observe_cli_exit(process.pid)
    except ChildProcessError:
        raise AgentRunnerError("CLI process ownership lost before retirement") from None


def _terminate_process_group(process: subprocess.Popen[bytes], threads: list[threading.Thread]) -> None:
    """Send SIGTERM and wait briefly, so that a tool can stop children in process groups of their own.

    The leader can be a wrapper that exits first. Open pipes show that a tool behind it is still busy.
    """
    _require_process_ownership(process)
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + CLI_TERMINATE_SECONDS
    while time.monotonic() < deadline:
        if _observe_cli_exit(process.pid) is not None and not any(thread.is_alive() for thread in threads):
            return
        time.sleep(0.01)


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    _require_process_ownership(process)
    uncertain = False
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin can report EPERM when only the reserved zombie leader remains.
        # Prove that exact membership through libproc; never ignore a live helper.
        uncertain = not _darwin_leader_only(process.pid)
        try:
            process.kill()
        except OSError:
            pass
    except OSError:
        uncertain = True
        try:
            process.kill()
        except OSError:
            pass
    try:
        process.wait(timeout=CLI_CLEANUP_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        uncertain = True
    if uncertain:
        raise AgentRunnerError("CLI cleanup uncertain")


def _darwin_leader_only(pid: int) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        exited = _observe_cli_exit(pid)
        if exited is None:
            return False
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        list_members = libproc.proc_listpgrppids
        list_members.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        list_members.restype = ctypes.c_int
        members = (ctypes.c_int * 2)()
        count = list_members(pid, members, ctypes.sizeof(members))
        return count == 1 and members[0] == pid
    except (OSError, AttributeError):
        return False
