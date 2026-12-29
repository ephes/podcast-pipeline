"""Read a finished transcript for the CMS and check that its times can belong to the uploaded audio."""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from html import escape, unescape
from pathlib import Path

from podcast_pipeline.file_inputs import read_regular_bytes

MAX_TRANSCRIPT_BYTES = 10 * 1024 * 1024
"""What django-cast accepts for one transcript file."""
_LENGTH_TOLERANCE_SECONDS = 2.0
_CLOCK = r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,9}))?"
_CLOCK_RE = re.compile(_CLOCK, re.ASCII)
_CUE_RE = re.compile(rf"^\s*{_CLOCK}\s*-->\s*{_CLOCK}(?:\s|$)", re.ASCII)
_VOICE_RE = re.compile(r"(<v(?:\.[^\s<>]*)?\s+)([^<>]*[^<>\s])")


@dataclass(frozen=True)
class FinishedTranscript:
    path: Path
    content: bytes = field(repr=False)
    sha256: str
    end_seconds: float
    has_speakers: bool
    same_download: bool = False
    """It came with the uploaded audio file in one Auphonic download; otherwise ``cms.transcript_file`` names it."""
    mismatch: str | None = None
    """What shows that it was made from other audio."""

    @property
    def content_type(self) -> str:
        return "application/json" if self.content.lstrip()[:1] == b"{" else "text/vtt"


def read_transcript(
    path: Path, *, same_download: bool = False, names: Mapping[str, str] | None = None
) -> FinishedTranscript:
    """Read WebVTT, SRT, Podlove or PodcastIndex JSON; ``ValueError`` when it has no text with times.

    ``names`` replaces speakers in WebVTT: Auphonic writes the ID of a track there, not the person's name.
    """
    content = read_regular_bytes(path, max_bytes=MAX_TRANSCRIPT_BYTES).removeprefix(b"\xef\xbb\xbf")
    text = content.decode("utf-8")
    if text.lstrip().startswith("{"):
        passages = list(_json_passages(text))
        ends = [end for end, _ in passages]
        has_speakers = any(speaker for _, speaker in passages)
    else:
        ends = [_seconds(*match.groups()[4:]) for line in text.splitlines() if (match := _CUE_RE.match(line))]
        has_speakers = _VOICE_RE.search(text) is not None
        if names:
            text = _VOICE_RE.sub(lambda voice: voice[1] + _voice_name(voice[2], names), text)
            content = text.encode("utf-8")
    if not ends:
        raise ValueError("expected WebVTT, SRT, Podlove or PodcastIndex JSON with times")
    return FinishedTranscript(
        path=path,
        content=content,
        sha256=hashlib.sha256(content).hexdigest(),
        end_seconds=max(ends),
        has_speakers=has_speakers,
        same_download=same_download,
    )


def _voice_name(written: str, names: Mapping[str, str]) -> str:
    name = names.get(unescape(written))
    return written if name is None else escape(name, quote=False)


def _json_passages(text: str) -> Iterator[tuple[float, bool]]:
    """End (or start) in seconds and whether a speaker is named, for each passage with text."""
    try:
        data = json.loads(text)
    except RecursionError as exc:
        raise ValueError("the JSON is nested too deeply") from exc
    podlove = "transcripts" in data
    segments = data.get("transcripts" if podlove else "segments")
    for item in segments if isinstance(segments, list) else []:
        if not isinstance(item, Mapping) or not isinstance(item.get("text" if podlove else "body"), str):
            continue
        if podlove:
            times = [_json_time(item.get(f"{name}_ms"), item.get(name)) for name in ("end", "start")]
            speaker = item.get("speaker") or item.get("voice")
        else:
            times = [_json_time(None, item.get(name)) for name in ("endTime", "startTime")]
            speaker = item.get("speaker")
        if times[1] is not None:
            yield times[1] if times[0] is None else max(times[0], times[1]), bool(speaker)


def _json_time(milliseconds: object, value: object) -> float | None:
    if isinstance(milliseconds, (int, float)) and not isinstance(milliseconds, bool):
        value = milliseconds / 1000
    if isinstance(value, str):
        match = _CLOCK_RE.fullmatch(value.strip())
        return _seconds(*match.groups()) if match else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def _seconds(hours: str | None, minutes: str, seconds: str, fraction: str | None) -> float:
    return int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds) + float(f"0.{fraction or 0}")


def audio_seconds(path: Path) -> float | None:
    """Length of an audio file from ``ffprobe``; ``None`` when that is not installed or cannot tell."""
    command = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        seconds = float(result.stdout.strip()) if result.returncode == 0 else 0.0
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def length_problem(transcript: FinishedTranscript, audio: Path) -> str | None:
    """A transcript that runs on after the end of the audio was made from another version of it."""
    length = audio_seconds(audio)
    if length is None or transcript.end_seconds <= length + _LENGTH_TOLERANCE_SECONDS:
        return None
    return (
        f"it ends at {_clock(transcript.end_seconds)}, but {audio.name} is only {_clock(length)} long, "
        "so it belongs to another version of the audio"
    )


def _clock(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 3600:02d}:{whole // 60 % 60:02d}:{whole % 60:02d}"
