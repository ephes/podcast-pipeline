from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Any

import pytest

from podcast_pipeline import agent_runners
from podcast_pipeline.agent_cli_config import AgentCliConfig
from podcast_pipeline.cli_process import AgentRunnerError
from podcast_pipeline.drafter_runner import DrafterCliRunner
from tests.session_support import assert_process_ends, time_out_once


def _make_runner(
    *,
    command: str = "echo",
    args: tuple[str, ...] = (),
    timeout: float | None = None,
) -> DrafterCliRunner:
    config = AgentCliConfig(role="drafter", command=command, args=args)
    return DrafterCliRunner(config=config, timeout_seconds=timeout)


def _fake_run_ok(
    stdout: str,
) -> Any:
    def fake_run(
        command: list[str],
        *,
        input: str,
        cwd: str | None,
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=stdout, stderr="")

    return fake_run


def test_run_parses_json_from_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {"summary_markdown": "hello", "bullets": ["a", "b"]}
    monkeypatch.setattr(agent_runners, "run_cli_process", _fake_run_ok(json.dumps(expected)))
    runner = _make_runner()
    assert runner.run("test prompt") == expected


def test_run_refuses_json_in_surrounding_text(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {"key": "value"}
    raw_output = f"Some preamble text\n{json.dumps(expected)}\nSome trailing text"
    monkeypatch.setattr(agent_runners, "run_cli_process", _fake_run_ok(raw_output))
    runner = _make_runner()
    with pytest.raises(AgentRunnerError, match="JSON"):
        runner.run("test prompt")


def test_run_refuses_trailing_text_with_braces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {"key": "value"}
    raw_output = (
        f"Some preamble text\n{json.dumps(expected)}\nSome trailing text with braces: {{not valid json object}}\n"
    )
    monkeypatch.setattr(agent_runners, "run_cli_process", _fake_run_ok(raw_output))
    runner = _make_runner()
    with pytest.raises(AgentRunnerError, match="JSON"):
        runner.run("test prompt")


def test_run_raises_on_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(
        command: list[str],
        *,
        input: str,
        cwd: str | None,
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=command, returncode=1, stdout="", stderr="something went wrong")

    monkeypatch.setattr(agent_runners, "run_cli_process", fake_run)
    runner = _make_runner()
    with pytest.raises(AgentRunnerError, match="exit code 1"):
        runner.run("test prompt")


def test_run_names_a_missing_cli_and_how_to_install_it() -> None:
    config = AgentCliConfig(role="drafter", command="no-such-drafter-cli", install_hint="https://cli.example/install")
    with pytest.raises(AgentRunnerError) as error:
        DrafterCliRunner(config=config).run("prompt")
    assert "Missing drafter CLI: `no-such-drafter-cli`." in str(error.value)
    assert "https://cli.example/install" in str(error.value)


def test_run_keeps_the_short_message_when_the_installed_cli_cannot_start(tmp_path: Path) -> None:
    broken = tmp_path / "broken-cli"
    broken.write_text("#!/no/such/interpreter\n")
    broken.chmod(0o755)
    config = AgentCliConfig(role="drafter", command=str(broken))
    with pytest.raises(AgentRunnerError, match="Drafter CLI could not start"):
        DrafterCliRunner(config=config).run("prompt")


def test_run_raises_on_empty_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_runners, "run_cli_process", _fake_run_ok(""))
    runner = _make_runner()
    with pytest.raises(AgentRunnerError, match="empty output"):
        runner.run("test prompt")


def test_run_raises_on_non_json_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_runners, "run_cli_process", _fake_run_ok("not json at all"))
    runner = _make_runner()
    with pytest.raises(AgentRunnerError, match="JSON"):
        runner.run("test prompt")


def test_run_passes_prompt_as_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_input: list[str] = []

    def fake_run(
        command: list[str],
        *,
        input: str,
        cwd: str | None,
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        captured_input.append(input)
        return subprocess.CompletedProcess(args=command, returncode=0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(agent_runners, "run_cli_process", fake_run)
    runner = _make_runner()
    runner.run("my prompt text")
    assert captured_input == ["my prompt text"]


def test_run_raises_agent_runner_error_on_timeout() -> None:
    runner = _make_runner(command="sleep", args=("5",), timeout=0.2)
    with pytest.raises(AgentRunnerError, match=r"Drafter CLI timed out after 0\.2 s"):
        runner.run("test prompt")


def test_default_timeout_is_passed_to_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PODCAST_PIPELINE_AGENT_TIMEOUT", raising=False)
    seen: list[float | None] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(kwargs["timeout"])
        return subprocess.CompletedProcess(args=command, returncode=0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(agent_runners, "run_cli_process", fake_run)
    _make_runner().run("test prompt")
    monkeypatch.setenv("PODCAST_PIPELINE_AGENT_TIMEOUT", "42")
    _make_runner().run("test prompt")
    _make_runner(timeout=7).run("test prompt")
    assert seen == [900.0, 42.0, 7.0]


def test_timeout_kills_processes_spawned_by_the_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A helper the CLI started must not outlive the timeout and keep writing to the workspace."""
    pid_file = tmp_path / "helper"
    script = f"sleep 600 & echo $! > {shlex.quote(str(pid_file))}; sleep 600"
    time_out_once(monkeypatch, lambda: pid_file.exists() and pid_file.read_text().endswith("\n"))
    runner = _make_runner(command="sh", args=("-c", script), timeout=0.3)
    with pytest.raises(AgentRunnerError, match="timed out"):
        runner.run("test prompt")
    assert_process_ends(int(pid_file.read_text()))
