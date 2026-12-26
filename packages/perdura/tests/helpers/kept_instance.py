"""Keep the files of an Instance whose Host runs, and put them back later.

The cache of the Instance is no store and stays as it is: the Linux sandbox
leaves folders there that nobody else may read.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from perdura.infra.persistence.instance.store_layout import instance_cache_root


def keep_instance(root: Path, kept: Path) -> None:
    """Copy every store of the Instance at `root` to `kept`."""

    cache = instance_cache_root(root)

    def no_store(folder: str, names: list[str]) -> set[str]:
        return {
            name
            for name in names
            if (path := Path(folder) / name) == cache or path.is_socket()
        }

    shutil.copytree(root, kept, symlinks=True, ignore=no_store)


def put_instance_back(root: Path, kept: Path) -> None:
    """Let `root` hold what `kept` does. The Host has stopped."""

    # Moved, not removed: that needs no access to the folders of the sandbox.
    lost = root.rename(kept.with_name(f"{kept.name}-lost"))
    kept.rename(root)
    cache = instance_cache_root(root)
    if (left := lost / cache.relative_to(root)).exists():
        left.rename(cache)


__all__ = ["keep_instance", "put_instance_back"]
