"""The commands in the README and the docs can be pasted into a terminal as they are."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
from typer.testing import CliRunner

from podcast_pipeline.entrypoints.cli import app

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").glob("[!_]*/*.md"))]


def _shell_blocks(text: str) -> list[str]:
    return re.findall(r"^```bash\n(.*?)^```", text, re.MULTILINE | re.DOTALL)


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.name)
def test_shell_commands_can_be_pasted_into_zsh(page: Path) -> None:
    for block in _shell_blocks(page.read_text(encoding="utf-8")):
        # An interactive zsh passes comments on as arguments and expands an unquoted `?` as a file pattern.
        unquoted = re.sub(r"'[^']*'|\"[^\"]*\"", "", block)
        assert not re.search(r"(^|\s)#", unquoted, re.MULTILINE), block
        assert "?" not in unquoted, block


def test_getting_started_commands_run_as_written(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Getting started\n")[1].split("\n## ")[0]
    (tmp_path / "tests").symlink_to(ROOT / "tests")
    monkeypatch.chdir(tmp_path)
    ran = []
    for block in _shell_blocks(section):
        for line in block.splitlines():
            command = shlex.split(line)
            if command[0] != "podcast" or "--web" in command:
                continue
            result = CliRunner().invoke(app, command[1:])
            assert result.exit_code == 0, f"{line}\n{result.output}"
            ran.append(command[1])
    assert ran == ["--help", "draft", "status"]


def test_tutorial_uses_one_episode_and_initializes_it_first() -> None:
    tutorial = (ROOT / "docs/tutorials/episode-workflow.md").read_text(encoding="utf-8")
    blocks = _shell_blocks(tutorial)
    assert set(re.findall(r"--workspace (\S+)", "\n".join(blocks))) == {"./workspaces/ep_001"}
    commands = [block for block in blocks if "podcast " in block]
    assert commands[0].startswith("podcast init --episode-id ep_001")
