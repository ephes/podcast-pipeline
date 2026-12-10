from __future__ import annotations

import pytest
from pydantic import ValidationError

from podcast_pipeline.domain.episode_yaml import EpisodeYaml
from podcast_pipeline.domain.models import EpisodeWorkspace


def test_episode_yaml_rejects_schema_version_mismatch() -> None:
    with pytest.raises(ValidationError):
        EpisodeYaml.model_validate({"episode_id": "ep_001", "schema_version": 2})


def test_workspace_rejects_schema_version_mismatch() -> None:
    with pytest.raises(ValidationError):
        EpisodeWorkspace.model_validate(
            {"episode_id": "ep_001", "root_dir": ".", "schema_version": 2},
        )


@pytest.mark.parametrize("name", ["language", "prompt"])
def test_episode_transcription_requires_text(name: str) -> None:
    with pytest.raises(ValidationError, match=name):
        EpisodeYaml.model_validate({"episode_id": "ep1", "transcription": {name: ["invalid"]}})


def test_episode_transcription_rejects_blank_language() -> None:
    with pytest.raises(ValidationError, match="language"):
        EpisodeYaml.model_validate({"episode_id": "ep1", "transcription": {"language": "  "}})
