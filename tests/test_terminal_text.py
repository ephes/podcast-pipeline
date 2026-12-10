from __future__ import annotations

import pytest

from podcast_pipeline.terminal_text import terminal_text


def test_value_that_fits_the_limit_stays_whole() -> None:
    assert terminal_text("abcdefghi", limit=10) == "abcdefghi"
    assert terminal_text("abcdefghij", limit=10) == "abcdefghij"


def test_longer_value_is_cut_to_the_limit_with_ellipsis() -> None:
    assert terminal_text("abcdefghijk", limit=10) == "abcdefg..."
    assert len(terminal_text("x" * 5000)) == 1000


def test_escapes_count_toward_the_limit_and_are_never_split() -> None:
    assert terminal_text("a\nb", limit=4) == "a\\nb"
    assert terminal_text("abcd\x1bz", limit=8) == "abcd..."
    assert terminal_text("ab\x1b", limit=6) == "ab\\x1b"


def test_controls_are_escaped() -> None:
    assert terminal_text("a\tb\rc\x00\x7f\x9b") == "a\\tb\\rc\\x00\\x7f\\x9b"


def test_format_characters_are_escaped_unambiguously() -> None:
    assert terminal_text("a‮b") == "a\\u202eb"
    assert terminal_text("\U000e0041") == "\\U000e0041"
    assert terminal_text("\U0001d173x") == "\\U0001d173x"


def test_printable_non_ascii_stays_unchanged() -> None:
    assert terminal_text("Grüße 🎙\ufe0f") == "Grüße 🎙\ufe0f"


@pytest.mark.parametrize(("limit", "expected"), [(3, "..."), (2, ".."), (0, ""), (-5, "")])
def test_tiny_limits_never_exceed_the_limit(limit: int, expected: str) -> None:
    assert terminal_text("abcdef", limit=limit) == expected
