"""Tell whether what a django-cast page has is still what this workspace sent."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from enum import StrEnum
from html.parser import HTMLParser
from typing import Any

_CHAPTER_RE = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:\.(\d{1,6}))?\s+(.*)", re.ASCII)
# Wagtail stores these under the shorter name.
_TAG_ALIASES = {"strong": "b", "em": "i"}


class CmsPart(StrEnum):
    """What can be edited on the site independently of the rest."""

    text = "text"
    audio = "audio"
    transcript = "transcript"


def fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def audio_fingerprint(fields: Mapping[str, Any]) -> str:
    """Hash of an Audio's title, subtitle and chapter marks, however the times are written."""
    chapters = [_chapter(line) for line in str(fields.get("chaptermarks") or "").splitlines() if line.strip()]
    return fingerprint([str(fields.get("title") or "").strip(), str(fields.get("subtitle") or "").strip(), chapters])


def _chapter(line: str) -> list[object]:
    match = _CHAPTER_RE.fullmatch(line.strip())
    if match is None:
        return [line.strip()]
    hours, minutes, seconds, fraction, title = match.groups()
    whole = int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
    return [whole * 1_000_000 + int((fraction or "").ljust(6, "0")), " ".join(title.split())]


def differing_fields(episode: Mapping[str, Any], payload: Mapping[str, Any]) -> list[str]:
    """The fields of ``payload`` for which the page has something else."""
    return [
        name for name, value in payload.items() if _comparable(name, episode.get(name)) != _comparable(name, value)
    ]


def _comparable(name: str, value: Any) -> Any:
    if name == "tags" and isinstance(value, list):
        return sorted(map(str, value))
    if name == "podcast_audio":
        return value.get("id") if isinstance(value, Mapping) else None
    if name in {"overview", "detail"} and isinstance(value, list):
        return [_block(block) for block in value]
    return value


def _block(block: Any) -> Any:
    if not isinstance(block, Mapping):
        return block
    value = block.get("value")
    if isinstance(value, str):
        value = _markup(value)
    elif block.get("type") == "audio" and isinstance(value, Mapping):
        value = value.get("id")
    return [block.get("type"), value]


class _Markup(HTMLParser):
    """Tags and text of rich text without the differences Wagtail makes when it stores it."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[object] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        kept = sorted((key, value or "") for key, value in attrs if key != "data-block-key")
        self.parts.append([_TAG_ALIASES.get(tag, tag), *kept])

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        self.parts.append(f"</{_TAG_ALIASES.get(tag, tag)}>")

    def handle_data(self, data: str) -> None:
        # Line breaks between two blocks are formatting, a space between two words is not.
        if data.strip() or "\n" not in data:
            self.parts.append({"text": re.sub(r"\s+", " ", data)})


def _markup(source: str) -> list[object]:
    parser = _Markup()
    parser.feed(source)
    parser.close()
    return parser.parts
