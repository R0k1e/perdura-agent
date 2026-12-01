"""Shared retention mechanism: delete every direct child not in a retained set.

`FilesystemNamespaceGenerationStore.remove_orphans`
(`perdura.infra.runtime.sandbox.namespace_generation_store`) and
`FilesystemPythonValueRepository.prune` (`perdura.infra.runtime.python_value_repository`)
each independently implemented the same pattern: take a caller-derived retained
set of direct-child names, delete every child not in it, drop staging-prefixed
entries unconditionally, and remove the root once it is empty. This module is
the one place that pattern lives; both stores call through it, and
`perdura.infra.runtime.execution.python_runtime_factory` reconciles the three
runtime-artifact directories (`boot/`, `media-inputs/`, `media-presentations/`)
through the same call at Task activation.

This module owns only the generic walk/delete/empty-root mechanics. Per-store
identity parsing, corruption exceptions, and root-shape validation stay with
each store, passed in as callbacks -- the two existing stores keep their exact
current guarantees (a symlink or non-directory member raising
`PythonValueCorrupt` for the Python value repository; no such check for the
namespace generation store, which never had one).
"""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path


def reconcile_retained_children(
    root: Path,
    retained: frozenset[str],
    *,
    keep_root_when_empty: bool = False,
    is_staging_name: Callable[[str], bool] | None = None,
    validate_root: Callable[[Path], None] | None = None,
    validate_candidate: Callable[[Path], None] | None = None,
) -> tuple[str, ...]:
    """Delete every direct child of `root` absent from `retained`.

    `retained` names exact direct-child basenames, already derived by the
    caller from canonical durable state -- this function trusts it and does
    no reconciliation of its own. A missing `root` is a silent no-op, matching
    both current stores: a Task or Job that never wrote anything into this
    directory has nothing to reconcile.

    `validate_root`, when given, runs once against an existing root before any
    child is touched (e.g. refusing a symlinked or non-directory root).
    `validate_candidate`, when given, runs against every non-staging direct
    child before the retained check, whether or not that child is ultimately
    kept -- this is where a store detects a member whose name cannot be its
    own identity, as `PythonValueCorrupt` did before this extraction.
    `is_staging_name` marks a child for unconditional removal (skipping
    `validate_candidate` and the retained check entirely), matching a staging
    directory left behind by an interrupted publish. A staging removal is a
    silent implementation-detail cleanup, not a reconciliation outcome, so it
    is never included in the returned names -- matching the Python value
    repository's `prune` before this extraction, which removed a staging
    directory without appending it to its own returned tuple.

    A removed directory is deleted with `shutil.rmtree`; a removed file with
    `unlink`. `root` itself is removed once empty unless `keep_root_when_empty`
    is set -- the one behavioral difference the two existing stores already
    had: the namespace generation store's `generations_root` disappears once
    orphan-free and empty, while the Python value repository's `python-values/`
    root is left in place.

    Returns the removed child names, sorted by name (the order they were
    visited in).
    """

    if not root.exists():
        return ()
    if validate_root is not None:
        validate_root(root)
    removed: list[str] = []
    for candidate in sorted(root.iterdir(), key=lambda item: item.name):
        if is_staging_name is not None and is_staging_name(candidate.name):
            _remove_child(candidate)
            continue
        if validate_candidate is not None:
            validate_candidate(candidate)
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
