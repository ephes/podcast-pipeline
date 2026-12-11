"""Bounded reads of a single regular file generation."""

from __future__ import annotations

import codecs
import hashlib
import os
import stat
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path


class FileByteLimitExceeded(ValueError):
    """A regular file exceeds its read budget."""


class FileGenerationChanged(ValueError):
    """The opened file changed identity or contents during a bounded read."""


def _generation(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _consume_regular_bytes(
    path: Path, consume: Callable[[bytes], None], *, max_bytes: int, dir_fd: int | None = None
) -> None:
    named = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Source must be a regular file within the byte limit")
        if before.st_size > max_bytes:
            raise FileByteLimitExceeded("Source must be a regular file within the byte limit")
        if _generation(named) != _generation(before):
            raise FileGenerationChanged("Source changed before open")
        size = 0
        while part := os.read(fd, min(64 * 1024, max_bytes + 1 - size)):
            size += len(part)
            if size > max_bytes:
                raise FileByteLimitExceeded("Source byte limit exceeded")
            consume(part)
        after = os.fstat(fd)
        current = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        if (
            _generation(before) != _generation(after)
            or _generation(before) != _generation(current)
            or size != before.st_size
        ):
            raise FileGenerationChanged("Source changed during read")
    finally:
        os.close(fd)


def read_regular_bytes(path: Path, *, max_bytes: int, dir_fd: int | None = None) -> bytes:
    parts: list[bytes] = []
    _consume_regular_bytes(path, parts.append, max_bytes=max_bytes, dir_fd=dir_fd)
    return b"".join(parts)


def sha256_regular_file(path: Path, *, max_bytes: int) -> str:
    """Hash a bounded regular file generation without retaining its contents."""
    digest = hashlib.sha256()
    _consume_regular_bytes(path, digest.update, max_bytes=max_bytes)
    return digest.hexdigest()


def sha256_regular_utf8(path: Path, *, max_bytes: int) -> str:
    """Validate UTF-8 and hash the original bytes of one bounded regular file generation."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    digest = hashlib.sha256()

    def consume(part: bytes) -> None:
        decoder.decode(part)
        digest.update(part)

    _consume_regular_bytes(path, consume, max_bytes=max_bytes)
    decoder.decode(b"", final=True)
    return digest.hexdigest()


def read_regular_utf8(path: Path, *, max_bytes: int, dir_fd: int | None = None) -> str:
    return read_regular_bytes(path, max_bytes=max_bytes, dir_fd=dir_fd).decode("utf-8")


def read_workspace_bytes(root: Path, reference: Path, *, max_bytes: int) -> bytes:
    """Anchor each component to owned directory descriptors, refusing symlinks/swaps."""
    if reference.is_absolute() or ".." in reference.parts or not reference.parts:
        raise ValueError("Expected a relative workspace file")
    root = root.resolve(strict=True)
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
        parent = os.open(root, flags)
        stack.callback(os.close, parent)
        directories: list[tuple[int | None, Path, int]] = [(None, root, parent)]
        for part in reference.parts[:-1]:
            child = os.open(part, flags, dir_fd=parent)
            stack.callback(os.close, child)
            directories.append((parent, Path(part), child))
            parent = child
        data = read_regular_bytes(Path(reference.name), max_bytes=max_bytes, dir_fd=parent)
        for containing, name, fd in directories:
            named = os.stat(name, dir_fd=containing, follow_symlinks=False)
            opened = os.fstat(fd)
            if not stat.S_ISDIR(named.st_mode) or (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
                raise ValueError("Workspace directory changed during read")
        return data


def read_workspace_utf8(root: Path, reference: Path, *, max_bytes: int) -> str:
    return read_workspace_bytes(root, reference, max_bytes=max_bytes).decode("utf-8")
