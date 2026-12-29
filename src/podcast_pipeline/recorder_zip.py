"""Read and unpack the ZIP a podcast recorder session is exported as (``manifest.json``, schema version 2)."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import tempfile
import zipfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from podcast_pipeline.control_json import load_control_json

MANIFEST_NAME = "manifest.json"
NOTES_NAME = "recording.md"
SAMPLE_RATE = 48_000
_SCHEMA_VERSION = 2
_BYTES_PER_FRAME = 3  # 24 bit, mono
_MAX_MANIFEST_BYTES = 1024 * 1024  # The recorder writes no larger one.
_STAGING_PREFIX = ".incoming-"
_COPY_BYTES = 1024 * 1024
_WAV_HEAD_BYTES = 4096
# The export puts the silence for a break in front of the upload chunk (about one second) the break lies in.
_CHUNK_TOLERANCE_FRAMES = 2 * SAMPLE_RATE
_ENTRY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,199}\.wav")
_READ_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError)


class RecorderZipError(ValueError):
    pass


class _ManifestModel(BaseModel):
    # Later recorder versions may add fields without a new schema version.
    model_config = ConfigDict(alias_generator=to_camel, strict=True, extra="ignore", frozen=True)


Frame = Annotated[int, Field(ge=0)]
TakeId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]


class AudioGap(_ManifestModel):
    start_frame: Frame
    estimated_loss_frames: Frame
    filled_frames: Frame
    export_frame: Frame | None = None


class OmittedSilence(_ManifestModel):
    export_frame: Frame
    duration_nanos: Frame


class Segment(_ManifestModel):
    start_frame: Frame
    wall_offset_nanos: int


class EmptyTake(_ManifestModel):
    take_id: TakeId
    participant_id: str
    display_name: str

    @property
    def name(self) -> str:
        return " ".join(self.display_name.split()) or "Unnamed"


class RecorderTrack(EmptyTake):
    joined_at_unix_nano: int
    audio_gaps: tuple[AudioGap, ...] = ()
    audio_gaps_omitted: Frame = 0
    omitted_silence: tuple[OmittedSilence, ...] = ()
    segments: tuple[Segment, ...] = ()

    def filled_nanos(self, gap: AudioGap) -> tuple[int, bool]:
        """The silence at a gap, and whether the export put it (up to about a second early) instead of the recorder."""
        if gap.filled_frames:
            return gap.filled_frames * 1_000_000_000 // SAMPLE_RATE, False
        start = offset = step = 0
        for segment in self.segments:
            if segment.start_frame > gap.start_frame:
                break
            step = segment.wall_offset_nanos - offset
            start, offset = segment.start_frame, segment.wall_offset_nanos
        if gap.start_frame - start > _CHUNK_TOLERANCE_FRAMES:
            return 0, False
        if gap.export_frame is not None:
            step -= sum(
                silence.duration_nanos
                for silence in self.omitted_silence
                if 0 <= gap.export_frame - silence.export_frame <= _CHUNK_TOLERANCE_FRAMES
            )
        return max(step, 0), True


class RecorderManifest(_ManifestModel):
    session_id: str = Field(min_length=1)
    sample_rate: int
    bit_depth: int
    channels: int
    tracks: tuple[RecorderTrack, ...]
    empty_takes: tuple[EmptyTake, ...] = ()


@dataclass(frozen=True)
class RecorderFile:
    track: RecorderTrack
    entry: zipfile.ZipInfo
    frames: int


@dataclass(frozen=True)
class RecorderExport:
    archive: zipfile.ZipFile
    manifest: RecorderManifest
    manifest_bytes: bytes
    files: tuple[RecorderFile, ...]  # by the time their people joined

    @property
    def dir_name(self) -> str:
        """Name the content: equal exports share a directory, a new export never touches the files of the old one."""
        digest = hashlib.sha256(self.manifest_bytes)
        for file in sorted(self.files, key=lambda file: file.entry.filename):
            digest.update(f"\n{file.entry.filename} {file.entry.file_size} {file.entry.CRC}".encode())
        return f"recording-{digest.hexdigest()[:12]}"

    def missing_from(self, target: Path) -> frozenset[str]:
        """Names of the files that ``target`` lacks."""
        names = {MANIFEST_NAME, NOTES_NAME, *(file.entry.filename for file in self.files)}
        return frozenset(name for name in names if not (target / name).exists())

    def changed_in(self, target: Path) -> list[str]:
        """Names of the WAVs in ``target`` that somebody cut or replaced since they were unpacked."""
        paths = {target / file.entry.filename: file.entry.file_size for file in self.files}
        return [path.name for path, size in paths.items() if path.exists() and path.stat().st_size != size]

    def size_of(self, names: frozenset[str]) -> int:
        return sum(file.entry.file_size for file in self.files if file.entry.filename in names)


@contextmanager
def open_recorder_zip(path: Path) -> Iterator[RecorderExport]:
    """Open an export and check everything that needs no complete read of its audio."""
    try:
        archive = zipfile.ZipFile(path)
    except (*_READ_ERRORS, OSError, ValueError) as exc:
        raise RecorderZipError(f"Cannot read the recorder ZIP {path}: {exc}. Save it again in the recorder.") from exc
    with archive:
        try:
            export = _read_export(archive)
        except (*_READ_ERRORS, OSError) as exc:
            raise _damaged(exc) from exc
        yield export


def parse_manifest(raw: bytes) -> RecorderManifest:
    try:
        data = load_control_json(raw)
    except ValueError as exc:
        raise RecorderZipError(f"{MANIFEST_NAME} is not valid JSON") from exc
    version = data.get("schemaVersion") if isinstance(data, dict) else None
    if type(version) is not int or version != _SCHEMA_VERSION:
        raise RecorderZipError(
            f"{MANIFEST_NAME} has schemaVersion {version!r}; this version of podcast-pipeline reads {_SCHEMA_VERSION}"
        )
    try:
        manifest = RecorderManifest.model_validate_json(raw)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in exc.errors()[:3])
        raise RecorderZipError(f"{MANIFEST_NAME} is not a recorder manifest: {details}") from exc
    if (manifest.sample_rate, manifest.bit_depth, manifest.channels) != (SAMPLE_RATE, 24, 1):
        raise RecorderZipError(f"{MANIFEST_NAME} must describe 48000 Hz, 24-bit mono audio")
    if not manifest.tracks:
        raise RecorderZipError(f"{MANIFEST_NAME} lists no track with audio")
    take_ids = [take.take_id for take in (*manifest.tracks, *manifest.empty_takes)]
    if len(set(take_ids)) != len(take_ids):
        raise RecorderZipError(f"{MANIFEST_NAME} lists a take twice")
    return manifest


def _read_export(archive: zipfile.ZipFile) -> RecorderExport:
    entries = archive.infolist()
    manifests = [entry for entry in entries if entry.filename == MANIFEST_NAME]
    if len(manifests) != 1:
        raise RecorderZipError(f"The ZIP needs exactly one {MANIFEST_NAME}. Use the ZIP as saved by the recorder.")
    with archive.open(manifests[0]) as stream:
        raw = stream.read(_MAX_MANIFEST_BYTES + 1)
    if len(raw) > _MAX_MANIFEST_BYTES:
        raise RecorderZipError(f"{MANIFEST_NAME} is larger than {_MAX_MANIFEST_BYTES} bytes")
    manifest = parse_manifest(raw)

    remaining = [entry for entry in entries if entry.filename != MANIFEST_NAME]
    files = []
    for track in sorted(manifest.tracks, key=lambda track: (track.joined_at_unix_nano, track.take_id)):
        matches = [entry for entry in remaining if entry.filename.endswith(f"-{track.take_id}.wav")]
        if len(matches) != 1:
            problem = "has no WAV" if not matches else "has several WAVs"
            raise RecorderZipError(f"Take {track.take_id} ({track.name}) {problem} in the ZIP")
        entry = matches[0]
        remaining.remove(entry)
        # The name becomes a file name, so nothing but a plain one may pass.
        if not _ENTRY_NAME_RE.fullmatch(entry.filename):
            raise RecorderZipError(f"Unsafe file name in the ZIP: {entry.filename!r}")
        files.append(RecorderFile(track=track, entry=entry, frames=_wav_frames(archive, entry)))
    if remaining:
        names = ", ".join(repr(entry.filename) for entry in remaining[:5])
        raise RecorderZipError(f"The ZIP contains files that {MANIFEST_NAME} does not list: {names}")
    return RecorderExport(archive=archive, manifest=manifest, manifest_bytes=raw, files=tuple(files))


def _wav_frames(archive: zipfile.ZipFile, entry: zipfile.ZipInfo) -> int:
    with archive.open(entry) as stream:
        head = stream.read(_WAV_HEAD_BYTES)
    if head[:4] not in (b"RIFF", b"RF64") or head[8:12] != b"WAVE":
        raise RecorderZipError(f"{entry.filename} is not a WAV file")
    fmt = b""
    long_size = None
    position = 12
    while position + 8 <= len(head):
        kind, size = head[position : position + 4], int.from_bytes(head[position + 4 : position + 8], "little")
        position += 8
        if kind == b"data":
            if head[:4] == b"RF64" and size == 0xFFFFFFFF and long_size is not None:
                size = long_size
            layout = [int.from_bytes(fmt[start:end], "little") for start, end in ((0, 2), (2, 4), (4, 8), (14, 16))]
            if layout != [1, 1, SAMPLE_RATE, 24]:
                raise RecorderZipError(f"{entry.filename} is not 48000 Hz, 24-bit mono PCM")
            if size % _BYTES_PER_FRAME or position + size + size % 2 != entry.file_size:
                raise RecorderZipError(f"{entry.filename} is not as long as its header says")
            return size // _BYTES_PER_FRAME
        if kind == b"fmt ":
            fmt = head[position : position + size]
        elif kind == b"ds64":
            long_size = int.from_bytes(head[position + 8 : position + 16], "little")
        position += size + size % 2
    raise RecorderZipError(f"{entry.filename} has no audio data")


def check_free_space(needed: int, directory: Path) -> None:
    free = shutil.disk_usage(directory).free
    if needed > free:
        raise RecorderZipError(
            f"Not enough space in {directory}: the recording needs {needed / 1e9:.1f} GB, {free / 1e9:.1f} GB are free"
        )


def unpack(export: RecorderExport, target: Path, names: frozenset[str], *, notes: str) -> None:
    """Unpack ``names`` into a hidden sibling directory first, so ``target`` only receives complete, checked files.

    Files that ``target`` already has are not touched: people may have worked on them.
    The caller makes sure that only one process unpacks into the workspace.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    for leftover in target.parent.glob(f"{_STAGING_PREFIX}*"):  # of a run that was killed
        shutil.rmtree(leftover, ignore_errors=True)
    check_free_space(export.size_of(names), target.parent)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=_STAGING_PREFIX) as staging_name:
        staging = Path(staging_name)
        for file in export.files:
            if file.entry.filename in names:
                _unpack_file(export.archive, file.entry, staging / file.entry.filename)
        (staging / NOTES_NAME).write_text(notes, encoding="utf-8")
        (staging / MANIFEST_NAME).write_bytes(export.manifest_bytes)
        target.mkdir(exist_ok=True)
        for name in names:
            (staging / name).replace(target / name)


def _unpack_file(archive: zipfile.ZipFile, entry: zipfile.ZipInfo, path: Path) -> None:
    try:
        with archive.open(entry) as source, path.open("xb") as target:
            _copy(source, target)
    except _READ_ERRORS as exc:
        raise _damaged(exc, entry.filename) from exc
    if path.stat().st_size != entry.file_size:
        raise _damaged("it is shorter than announced", entry.filename)


def _copy(source: IO[bytes], target: IO[bytes]) -> None:
    shutil.copyfileobj(source, target, _COPY_BYTES)  # Reading to the end also checks the CRC.
    target.flush()
    os.fsync(target.fileno())


def _damaged(cause: object, name: str | None = None) -> RecorderZipError:
    where = f" at {name}" if name else ""
    return RecorderZipError(f"The recorder ZIP is damaged{where}: {cause}. Save it again in the recorder.")


def remove_unpacked(directory: Path) -> bool:
    """Remove the files an ingest put into ``directory``; anything else in it stays. Return whether it is gone."""
    try:
        manifest = parse_manifest((directory / MANIFEST_NAME).read_bytes())
    except (OSError, RecorderZipError):
        return not directory.exists()
    take_ids = tuple(f"-{track.take_id}.wav" for track in manifest.tracks)
    with contextlib.suppress(OSError):
        for path in list(directory.iterdir()):
            if path.name == NOTES_NAME or (_ENTRY_NAME_RE.fullmatch(path.name) and path.name.endswith(take_ids)):
                path.unlink()
        (directory / MANIFEST_NAME).unlink()
        directory.rmdir()
    return not directory.exists()
