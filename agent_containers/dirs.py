from __future__ import annotations

import contextlib
import os
from pathlib import Path


def open_dir(parent: int, name: str, *, create: bool) -> int:
    if create:
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, 0o755, dir_fd=parent)
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def make_dirs(root: Path, relative: str) -> None:
    *parents, last = relative.split("/")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in parents:
            child = open_dir(directory, name, create=True)
            os.close(directory)
            directory = child
        with contextlib.suppress(FileExistsError):
            os.mkdir(last, 0o755, dir_fd=directory)
    finally:
        os.close(directory)
