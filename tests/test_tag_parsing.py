from __future__ import annotations

import pytest

from podcast_pipeline.domain.models import AssetKind
from podcast_pipeline.tag_assets import render_tags
from podcast_pipeline.tag_parsing import normalize_tag_values, parse_tag_list


def test_parse_tag_list_prefers_bullets() -> None:
    text = "# Tags\n\n- Python\n- LLM\nNot used line\n"
    assert parse_tag_list(text) == ["Python", "LLM"]


def test_parse_tag_list_supports_common_separators() -> None:
    assert parse_tag_list("python, llm; devops | django") == ["python", "llm", "devops", "django"]


def test_parse_tag_list_keeps_separator_free_lines_in_mixed_input() -> None:
    assert parse_tag_list("python, llm\ndevops") == ["python", "llm", "devops"]


def test_parse_tag_list_space_blob_threshold() -> None:
    short_line = "python llm devops"
    assert parse_tag_list(short_line) == [short_line]

    long_line = "python llm agentic coding devops django postgres claude gemini"
    assert parse_tag_list(long_line) == [
        "python",
        "llm",
        "agentic",
        "coding",
        "devops",
        "django",
        "postgres",
        "claude",
        "gemini",
    ]


def test_normalize_tag_values_uses_casefold() -> None:
    assert normalize_tag_values(["Straße", "strasse", "LLM", "llm"]) == ["Straße", "LLM"]


def test_parse_tag_list_can_keep_long_lines_whole() -> None:
    line = "one two three four five six seven eight"
    assert parse_tag_list(line, split_words=False) == [line]


def test_parse_tag_list_takes_mixed_bullets_in_source_order() -> None:
    assert parse_tag_list("+ Python\n- Audio\n* Django\n+\tC++\n- python\n") == ["Python", "Audio", "Django", "C++"]


def test_parse_tag_list_plus_bullet_needs_whitespace() -> None:
    assert parse_tag_list("+1\n+ \n++ Doppel\n- Audio\n") == ["Audio"]
    assert parse_tag_list("+1, C++") == ["+1", "C++"]
    assert parse_tag_list("+ +1\n+ C++ \n") == ["+1", "C++"]


def test_parse_tag_list_keeps_lenient_dash_and_star_bullets() -> None:
    assert parse_tag_list("-Python\n*LLM\n-- Audio\n") == ["Python", "LLM", "Audio"]


def test_parse_tag_list_plus_bullets_take_precedence_over_plain_lines() -> None:
    assert parse_tag_list("# Tags\nNot used line\n+ Python\n") == ["Python"]


@pytest.mark.parametrize("keywords", [["+ Audio"], ["+ Audio", "Python"], ["+ C++", "+1"]])
def test_itunes_keywords_starting_with_plus_round_trip(keywords: list[str]) -> None:
    assert parse_tag_list(render_tags(AssetKind.itunes_keywords.value, keywords)) == keywords


def test_parse_tag_list_keeps_one_line_keywords_starting_with_plus() -> None:
    assert parse_tag_list("+ Audio\n") == ["+ Audio"]
    assert parse_tag_list("+ Audio, Python\n") == ["+ Audio", "Python"]
    assert parse_tag_list("# iTunes keywords\n\n+ Audio; Python | Django\n") == ["+ Audio", "Python", "Django"]
    assert parse_tag_list("+ Audio, Python\n+ Django\n") == ["Audio, Python", "Django"]
