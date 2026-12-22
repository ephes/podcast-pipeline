"""Commands report a broken episode.yaml with its place instead of a traceback."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from podcast_pipeline.entrypoints.cli import app


@pytest.mark.parametrize(
    "command",
    [
        ["produce"],
        ["produce", "--dry-run"],
        ["cms-draft"],
        ["cms-draft", "--dry-run"],
        ["cms-publish"],
        ["review", "--fake-runner"],
    ],
    ids=" ".join,
)
def test_duplicate_episode_key_is_reported(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("cms:\n  base_url: https://cms.test/\n", encoding="utf-8")
    monkeypatch.setenv("PODCAST_PIPELINE_CONFIG", str(config))
    episode_yaml = tmp_path / "episode" / "episode.yaml"
    episode_yaml.parent.mkdir()
    episode_yaml.write_text("episode_id: one\nepisode_id: two\n", encoding="utf-8")

    result = CliRunner().invoke(app, [*command, "--workspace", str(episode_yaml.parent)])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.output == f"Error: Duplicate YAML key at {episode_yaml}, line 2, column 1\n"
