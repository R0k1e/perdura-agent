"""Shared retention mechanism: delete every direct child not in a retained set.

The Instance cache areas reconcile their entries through it: the caller derives
the retained set of direct-child names, and every other child is deleted.
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


def reconcile_retained_children(
    root: Path,
    retained: frozenset[str],
    *,
    keep_root_when_empty: bool = False,
) -> tuple[str, ...]:
    """Delete every direct child of `root` absent from `retained`.

    `retained` names exact direct-child basenames, already derived by the
    caller from canonical durable state -- this function trusts it and does
    no reconciliation of its own. A missing `root` is a silent no-op: an area
    that never held an entry has nothing to reconcile.

    A removed directory is deleted with `shutil.rmtree`; a removed file with
    `unlink`. `root` itself is removed once empty unless `keep_root_when_empty`
    is set.

    Returns the removed child names, sorted by name (the order they were
    visited in).
    """

    if not root.exists():
        return ()
    removed: list[str] = []
    for candidate in sorted(root.iterdir(), key=lambda item: item.name):
        if candidate.name in retained:
            continue
        _remove_child(candidate)
        removed.append(candidate.name)
    if not keep_root_when_empty and root.exists() and not any(root.iterdir()):
        root.rmdir()
    return tuple(removed)


def _remove_child(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        repaired: set[Path] = set()
        while True:
            try:
                shutil.rmtree(path)
                return
            except PermissionError as error:
                if not isinstance(error.filename, str):
                    raise
                blocked = Path(error.filename)
                if not blocked.is_relative_to(path) or blocked in repaired:
                    raise
                metadata = blocked.lstat()
                if (
                    not stat.S_ISDIR(metadata.st_mode)
                    or metadata.st_uid != os.geteuid()
                ):
                    raise
                # Overlayfs leaves owner-held work directories at mode 000.
                # Only a tree already selected for removal is made searchable.
                blocked.chmod(
                    stat.S_IMODE(metadata.st_mode) | stat.S_IRWXU,
                    follow_symlinks=False,
                )
                repaired.add(blocked)
    path.unlink()


__all__ = ["reconcile_retained_children"]
