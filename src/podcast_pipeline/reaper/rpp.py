"""Line-preserving editing of REAPER's plain audio items."""

import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

TOKEN = re.compile(r"""(?:FILE|ITEM\s+1)\s+(?:"([^"]*)"|'([^']*)'|`([^`]*)`|([^\s"'`]+))(?=\s|$)""")
ROOT = ("REAPER_PROJECT",)
TRACK = (*ROOT, "TRACK")
ITEM = (*TRACK, "ITEM")


def media_path(line: str) -> str:
    match = TOKEN.match(line.strip())
    if not match:
        raise ValueError("Invalid RPP media reference")
    return next(value for value in match.groups() if value is not None)


def scoped(lines: list[str]) -> Iterator[tuple[int, tuple[str, ...], str]]:
    """Yield the enclosing chunks, including the chunk being closed on '>'."""
    stack: list[str] = []
    for index, line in enumerate(lines):
        words = line.split(maxsplit=1)
        if not words:
            continue
        key = words[0]
        if not stack and (index or key != "<REAPER_PROJECT"):
            raise ValueError("Expected one REAPER_PROJECT")
        yield index, tuple(stack), key
        if key.startswith("<"):
            stack.append(key[1:])
        elif key == ">":
            stack.pop()
    if stack or not lines:
        raise ValueError("Incomplete RPP")


@dataclass(frozen=True)
class Item:
    start: float
    end: float
    offset: float
    file: Path
    first: int
    last: int

    def segment(self, a: float, b: float, shift: float) -> "Item":
        return replace(self, start=a - shift, end=b - shift, offset=self.offset + (a - self.start))


def _number(value: str) -> float:
    result = float(value.partition(" ")[0])
    if not math.isfinite(result) or result < 0:
        raise ValueError("Invalid RPP time")
    return result


def _item(lines: list[str], first: int, last: int, folder: Path) -> Item:
    fields: dict[str, str] = {}
    for line in lines[first + 1 : last]:
        parts = line.split(maxsplit=1)
        if not parts or parts[0] == ">":
            continue
        key = parts[0]
        if key in fields or key in {"TAKE", "SM"} or (key.startswith("<") and key != "<SOURCE"):
            raise ValueError(f"Unsupported audio item at line {first + 1}: {key}")
        fields[key] = parts[1] if len(parts) > 1 else ""
    if (
        not {"FILE", "POSITION", "LENGTH", "<SOURCE"} <= fields.keys()
        or _number(fields.get("PLAYRATE", "1")) != 1
        or _number(fields.get("LOOP", "0")) != 0
    ):
        raise ValueError("Expected plain audio items at playback rate 1")
    path = (folder / media_path("FILE " + fields["FILE"])).resolve()
    if not path.is_relative_to(folder / "Recordings") or not path.is_file() or '"' in str(path):
        raise ValueError(f"Expected local media in Recordings/: {path}")
    start = _number(fields["POSITION"])
    end = start + _number(fields["LENGTH"])
    if not start < end or not math.isfinite(end):
        raise ValueError("Invalid item length")
    return Item(start, end, _number(fields.get("SOFFS", "0")), path, first, last)


@dataclass(frozen=True)
class Project:
    folder: Path
    lines: list[str]
    newline: str
    items: list[Item]
    markers: dict[int, tuple[int, float, str]]
    first_track: int

    @classmethod
    def parse(cls, folder: Path, text: str) -> "Project":
        lines = text.splitlines()
        tracks: list[int] = []
        items: list[Item] = []
        markers: dict[int, tuple[int, float, str]] = {}
        first = 0
        for index, scope, key in scoped(lines):
            if key == "PT" and "ENV" in scope[-1] and _number(lines[index].split(maxsplit=1)[1]) != 0:
                raise ValueError("Cut projects with automation or tempo changes manually")
            if scope == ROOT and key == "MARKER":
                _, number, time, rest = lines[index].split(maxsplit=3)
                markers[index] = (int(number), _number(time), rest)
            elif scope == ROOT and key == "<TRACK":
                tracks.append(index)
            elif scope == TRACK and key == "<ITEM":
                first = index
            elif scope == ITEM and key == ">":
                items.append(_item(lines, first, index, folder))
        if not items:
            raise ValueError("No audio items")
        return cls(folder, lines, "\r\n" if "\r\n" in text else "\n", items, markers, tracks[0])

    def render(self, pieces: list[Item], times: dict[int, float], extra: list[tuple[float, str]]) -> str:
        replacements: dict[int, list[str]] = {item.first: [] for item in self.items}
        for item in pieces:
            replacements[item.first].extend(self._render_item(item))
        skip = {i for item in self.items for i in range(item.first + 1, item.last + 1)}
        output: list[str] = []
        next_id = max((marker[0] for marker in self.markers.values()), default=0) + 1
        for index, line in enumerate(self.lines):
            if index == self.first_track:
                for number, (time, name) in enumerate(extra, next_id):
                    label = " ".join(name.split()).replace('"', "'")
                    output.append(f'  MARKER {number} {time:.9f} "{label}" 0 0 1 B')
            if index in self.markers:
                marker, _, rest = self.markers[index]
                line = f"  MARKER {marker} {times[index]:.9f} {rest}"
            if index not in skip:
                output.extend(replacements.get(index, [line]))
        return self.newline.join(output) + self.newline

    def _render_item(self, item: Item) -> Iterator[str]:
        block = self.lines[item.first : item.last + 1]
        indent = block[0].split("<")[0] + "  "
        yield block[0]
        yield f"{indent}POSITION {item.start:.9f}"
        yield f"{indent}LENGTH {item.end - item.start:.9f}"
        yield f"{indent}FADEIN 1 0.02 0 1 0 0 0"
        yield f"{indent}FADEOUT 1 0.02 0 1 0 0 0"
        offset_written = False
        for line in block[1:]:
            key = line.strip().split(" ", 1)[0].split("\t", 1)[0]
            if key in {"SOFFS", "PLAYRATE", "<SOURCE"} and not offset_written:
                yield f"{indent}SOFFS {item.offset:.9f}"
                offset_written = True
            if key in {"POSITION", "LENGTH", "IID", "SOFFS", "FADEIN", "FADEOUT"}:
                continue
            if key in {"GUID", "IGUID"}:
                line = f"{indent}{key} {{{str(uuid4()).upper()}}}"
            if key == "FILE":
                line = f'{indent}  FILE "{item.file.relative_to(self.folder)}"'
            yield line
