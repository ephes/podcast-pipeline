"""Publish a prepared episode workspace without claiming an occupied target."""

from __future__ import annotations

import ctypes
import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import typer

from podcast_pipeline.workspace_store import EpisodeWorkspaceStore


def _rename_new_directory(source: Path, target: Path) -> None:
    # POSIX rename can silently replace an empty directory created during preparation.
    if sys.platform == "win32":
        source.rename(target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        result = libc.renameat2(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "Exclusive directory rename unavailable")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), target)


@contextmanager
def new_workspace(target: Path) -> Iterator[EpisodeWorkspaceStore]:
    if os.path.lexists(target):
        raise typer.BadParameter(f"workspace already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".workspace-") as directory:
        root = Path(directory) / "episode"
        root.mkdir()
        yield EpisodeWorkspaceStore(root)
        try:
            _rename_new_directory(root, target)
        except FileExistsError as exc:
            raise typer.BadParameter(f"workspace already exists: {target}") from exc
        except (AttributeError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno not in {errno.ENOSYS, errno.EINVAL, errno.ENOTSUP}:
                raise
            raise typer.BadParameter(
                "Cannot publish a complete workspace exclusively here. "
                "Choose a destination on a local filesystem supporting exclusive directory rename "
                "on macOS, Linux or Windows."
            ) from exc
