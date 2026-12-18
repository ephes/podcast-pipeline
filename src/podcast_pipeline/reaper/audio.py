"""Small mono windows from the original recordings, without REAPER effects."""

from __future__ import annotations

import math
import subprocess
from array import array
from collections.abc import Iterator
from pathlib import Path
from tempfile import TemporaryFile

from .rpp import Item

RATE = 16000
FRAME = RATE // 100
BEEP = array("f", (0.1 * math.sin(2 * math.pi * 880 * i / RATE) if i < RATE // 4 else 0 for i in range(RATE // 2)))


def _windows(items: list[Item], start: float, end: float, *, fade: bool) -> Iterator[tuple[int, array[float]]]:
    for item in items:
        a, b = max(start, item.start), min(end, item.end)
        count = round((b - a) * RATE)
        if count <= 0:
            continue
        pcm = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-ss",
                f"{item.offset + a - item.start:.9f}",
                "-i",
                str(item.file),
                "-t",
                f"{b - a:.9f}",
                "-ar",
                str(RATE),
                "-ac",
                "1",
                "-f",
                "f32le",
                "-",
            ],
            check=True,
            stdout=subprocess.PIPE,
        ).stdout
        samples = array("f", pcm)
        if not samples or len(samples) < count - FRAME:
            raise ValueError(f"Short audio at {a:.3f}s: {item.file.name}")
        if fade:
            for i in range(min(len(samples), 2 * FRAME)):
                samples[i] *= min(1, (a - item.start + i / RATE) / 0.02)
                samples[-1 - i] *= min(1, (item.end - b + i / RATE) / 0.02)
        yield round((a - start) * RATE), samples


def snap(items: list[Item], time: float, duration: float) -> float:
    """Minimize the sum of per-item RMS levels, avoiding phase cancellation."""
    a, b = max(0.0, time - 0.35), min(time + 0.35, duration)
    levels = [0.0] * int((b - a) * 100 + 1e-6)
    if len(levels) < 5 or time in (0, duration):
        return time
    for offset, samples in _windows(items, a, b, fade=False):
        for i in range(len(levels)):
            frame = samples[max(0, i * FRAME - offset) : max(0, (i + 1) * FRAME - offset)]
            levels[i] += math.sqrt(sum(x * x for x in frame) / FRAME)
    best = min(range(2, len(levels) - 2), key=lambda i: (sum(levels[i - 2 : i + 3]), abs(a + (i + 0.5) / 100 - time)))
    return round(a + (best + 0.5) / 100, 6)


def preview(items: list[Item], clips: list[tuple[float, float]], path: Path) -> None:
    with TemporaryFile(dir=path.parent) as pcm:
        for start, end in clips:
            BEEP.tofile(pcm)
            # Bound memory even for a long candidate.
            while start < end:
                stop = min(start + 15, end)
                mix = array("f", [0]) * round((stop - start) * RATE)
                for offset, samples in _windows(items, start, stop, fade=True):
                    for i, x in enumerate(samples[: len(mix) - offset], offset):
                        mix[i] += x
                mix.tofile(pcm)
                start = stop
        pcm.seek(0)
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "f32le",
                "-ar",
                str(RATE),
                "-ac",
                "1",
                "-i",
                "pipe:0",
                "-af",
                "alimiter=limit=0.95:latency=1",
                "-b:a",
                "96k",
                str(path),
            ],
            stdin=pcm,
            check=True,
        )
