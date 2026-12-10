from __future__ import annotations

import re
from collections.abc import Sequence


def parse_tag_list(text: str | None, *, split_words: bool = True) -> list[str]:
    """Parse bullet, separator or line-based tag text.

    With *split_words* (the default) a single separator-free line of eight or more words
    is treated as a space-separated keyword blob and split into words.
    """
    if text is None:
        return []

    items = _extract_bullet_items(text)
    if items:
        return normalize_tag_values(items)

    return _parse_non_bulleted_tag_items(_content_lines(text), split_words=split_words)


def normalize_tag_values(items: Sequence[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in items:
        value = raw.strip()
        if not value:
            continue
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(value)
    return out


def itunes_keyword_delimiter_error(keywords: Sequence[str]) -> str | None:
    if any("," in keyword for keyword in keywords):
        return "Entries in itunes_keywords must not contain commas"
    return None


_TAG_SEPARATORS = (",", ";", "|")


def fits_comma_separated_example(tag: str) -> bool:
    """A single-line term must parse as one keyword even at the start of the list."""
    return not tag.startswith(("-", "*", "#")) and not any(separator in tag for separator in _TAG_SEPARATORS)


def _extract_bullet_items(text: str) -> list[str]:
    """Collect list items in source order.

    `-` and `*` bullets keep their lenient form (no space needed, repeated markers
    dropped). A `+` bullet needs whitespace after one `+`, so tags such as `+1` stay
    plain lines and `+ C++` yields `C++`. `+` bullets need at least two content lines:
    a single line keeps the one-line keyword format, whose first keyword may start
    with `+ ` (`+ Audio` or `+ Audio, Python`).
    """
    lines = _content_lines(text)
    plus_bullets = len(lines) > 1
    items: list[str] = []
    for stripped in lines:
        if stripped.startswith(("-", "*")):
            item = stripped.lstrip("-*").strip()
        elif plus_bullets and len(stripped) > 1 and stripped[0] == "+" and stripped[1].isspace():
            item = stripped[1:].strip()
        else:
            continue
        if item:
            items.append(item)
    return items


def _content_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def _parse_non_bulleted_tag_items(lines: list[str], *, split_words: bool) -> list[str]:
    if not lines:
        return []

    segments, saw_separator = _split_all_tag_segments(lines)
    if saw_separator:
        return normalize_tag_values(segments)

    if split_words and len(lines) == 1:
        words = _split_keyword_blob(lines[0])
        if words:
            return normalize_tag_values(words)

    return normalize_tag_values(lines)


def _split_all_tag_segments(lines: list[str]) -> tuple[list[str], bool]:
    segments: list[str] = []
    saw_separator = False
    for line in lines:
        line_segments, line_had_separator = _split_tag_segments(line)
        segments.extend(line_segments)
        saw_separator = saw_separator or line_had_separator
    return segments, saw_separator


def _split_tag_segments(line: str) -> tuple[list[str], bool]:
    stripped = line.strip()
    if not stripped:
        return [], False
    if any(separator in stripped for separator in _TAG_SEPARATORS):
        return [part.strip() for part in re.split(r"[;,|]", stripped) if part.strip()], True
    return [stripped], False


def _split_keyword_blob(line: str) -> list[str]:
    words = [item for item in re.split(r"\s+", line) if item]
    if len(words) < 8:
        return []
    return words
