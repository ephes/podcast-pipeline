"""A `#` at the start of a value is a heading only with a space after it."""

from __future__ import annotations

from pathlib import Path

import pytest

from podcast_pipeline.auphonic_payload import _resolve_metadata
from podcast_pipeline.cms_draft import _first_line, _plain_text
from podcast_pipeline.domain.models import TextFormat
from podcast_pipeline.workspace_store import EpisodeWorkspaceLayout


def _auphonic_metadata(workspace: Path, asset_id: str, text: str, fmt: TextFormat) -> dict[str, object]:
    path = EpisodeWorkspaceLayout(root=workspace).selected_text_path(asset_id, fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return _resolve_metadata(config={}, episode_yaml={"episode_id": "ep_001"}, workspace=workspace)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("#100DaysOfCode im Rückblick\n", "#100DaysOfCode im Rückblick"),
        ("# Titel (Kandidat 1)\n\n#1 der Umfrage\n", "#1 der Umfrage"),
        ("# Titel (Kandidat 1)\n\nPython 3.15\n", "Python 3.15"),
        ("C# und F#\n", "C# und F#"),
        ("# Einführung in C# und F#\n", "Einführung in C# und F#"),
        # Without any other line the heading is the value.
        ("# Python 3.15 ist da\n", "Python 3.15 ist da"),
    ],
)
def test_title_starting_with_a_hash_is_used(tmp_path: Path, text: str, expected: str) -> None:
    assert _first_line(text) == expected
    assert _plain_text(text) == expected
    assert _auphonic_metadata(tmp_path, "title_detail", text, TextFormat.plain)["title"] == expected


@pytest.mark.parametrize("text", ["", "\n", "#\n", "# Titel\n\n## Noch einer\n"])
def test_value_without_text_stays_missing(tmp_path: Path, text: str) -> None:
    assert _first_line(text) is None
    assert _plain_text(text) == ""
    assert _auphonic_metadata(tmp_path, "title_detail", text, TextFormat.plain)["title"] == "ep_001"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("#Python\n\nWir reden über 3.15.\n", "#Python\n\nWir reden über 3.15."),
        ("# Titel\n\n#Python\n", "#Python"),
        ("\n## Titel\n\nText\n", "Text"),
    ],
)
def test_auphonic_description_keeps_a_leading_hashtag_line(tmp_path: Path, text: str, expected: str) -> None:
    assert _auphonic_metadata(tmp_path, "description", text, TextFormat.markdown)["description"] == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("#Python\nMehr dazu.\n", "#Python Mehr dazu."),
        ("# Kurz\n\nErster Absatz.\n\nZweiter Absatz.\n", "Erster Absatz. Zweiter Absatz."),
    ],
)
def test_auphonic_and_cms_get_the_whole_summary(tmp_path: Path, text: str, expected: str) -> None:
    assert _auphonic_metadata(tmp_path, "summary_short", text, TextFormat.plain)["summary"] == expected
    assert _plain_text(text) == expected
