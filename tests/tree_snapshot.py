"""Shared recursive filesystem inspection for test snapshots."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


TreeSnapshotKind = Literal["directory", "file", "symlink"]


@dataclass(frozen=True)
class TreeSnapshotEntry:
    relative_path: str
    kind: TreeSnapshotKind
    mode: int
    mtime_ns: int
    inode: int
    payload: bytes
    children: tuple[str, ...]
    is_symlinked_directory: bool


def iter_tree_entries(root: Path) -> Iterator[TreeSnapshotEntry]:
    """Inspect a tree without following directory symlinks."""

    def inspect(path: Path) -> Iterator[TreeSnapshotEntry]:
        metadata = path.lstat()
        relative_path = path.relative_to(root).as_posix()

        if stat.S_ISLNK(metadata.st_mode):
            yield TreeSnapshotEntry(
                relative_path=relative_path,
                kind="symlink",
                mode=metadata.st_mode,
                mtime_ns=metadata.st_mtime_ns,
                inode=metadata.st_ino,
                payload=os.readlink(path).encode(),
                children=(),
                is_symlinked_directory=path.is_dir(),
            )
            return

        if stat.S_ISDIR(metadata.st_mode):
            descendants = sorted(path.iterdir(), key=lambda child: child.name)
            yield TreeSnapshotEntry(
                relative_path=relative_path,
                kind="directory",
                mode=metadata.st_mode,
                mtime_ns=metadata.st_mtime_ns,
                inode=metadata.st_ino,
                payload=b"",
                children=tuple(child.name for child in descendants),
                is_symlinked_directory=False,
            )
            for descendant in descendants:
                yield from inspect(descendant)
            return

        yield TreeSnapshotEntry(
            relative_path=relative_path,
            kind="file",
            mode=metadata.st_mode,
            mtime_ns=metadata.st_mtime_ns,
            inode=metadata.st_ino,
            payload=path.read_bytes(),
            children=(),
            is_symlinked_directory=False,
        )

    yield from inspect(root)
