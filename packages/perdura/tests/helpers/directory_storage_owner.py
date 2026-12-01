"""Explicit storage ownership for standalone filesystem materialization tests."""

import os
from collections.abc import Callable
from functools import partial
from pathlib import Path
from stat import S_ISDIR

import pytest


def directory_storage_guard(
    root: Path, *, request: pytest.FixtureRequest
) -> Callable[[], None]:
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    request.addfinalizer(partial(os.close, descriptor))
    initial = os.fstat(descriptor)
    identity = (initial.st_dev, initial.st_ino)
    if not S_ISDIR(initial.st_mode):
        raise ValueError("A test storage owner requires an existing directory")

    def require_available() -> None:
        observed = root.stat()
        if (
            not S_ISDIR(observed.st_mode)
            or (observed.st_dev, observed.st_ino) != identity
        ):
            raise RuntimeError(
                "The test storage directory no longer belongs to its owner"
            )

    return require_available
