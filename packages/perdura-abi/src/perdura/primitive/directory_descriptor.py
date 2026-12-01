"""Anchor directory traversal without following replaced path components."""

import os
from contextlib import ExitStack
from pathlib import Path


def open_directory(root: Path, parts: tuple[str, ...], descriptors: ExitStack) -> int:
    absolute_root = root.absolute()
    directory_fd = os.open(
        absolute_root.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    )
    descriptors.callback(os.close, directory_fd)
    for component in (*absolute_root.parts[1:], *parts):
        directory_fd = os.open(
            component,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=directory_fd,
        )
        descriptors.callback(os.close, directory_fd)
    return directory_fd
