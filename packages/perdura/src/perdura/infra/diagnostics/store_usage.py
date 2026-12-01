"""Logical bytes under Context roots and cache roots, measured on each read.

One walk per root, by `lstat`: a regular file contributes its size once per
inode, a symbolic link is neither followed nor counted, and a directory that
cannot be listed makes the whole figure unavailable rather than smaller.
Nothing measured here is persisted or cached.
"""

from __future__ import annotations

import datetime
import os
import stat
from collections.abc import Callable, Iterable
from pathlib import Path

from anyio import to_thread
from perdura.abi.observability import (
    CacheRootUsageView,
    RuntimeStorageView,
    StoreBytesView,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.primitive.identities import ContextId

type _Measured = int | str
"""A byte count, or the reason the measurement failed."""


def _measure(root: Path) -> _Measured:
    if not root.exists():
        return 0
    seen: set[tuple[int, int]] = set()
    total = 0
    pending = [root]
    directory = root
    try:
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as children:
                for child in children:
                    metadata = child.stat(follow_symlinks=False)
                    if stat.S_ISDIR(metadata.st_mode):
                        pending.append(Path(child.path))
                    elif stat.S_ISREG(metadata.st_mode):
                        inode = (metadata.st_dev, metadata.st_ino)
                        if inode not in seen:
                            seen.add(inode)
                            total += metadata.st_size
    except OSError as error:
        return f"{type(error).__name__}: {error.filename or directory}"
    return total


def _view(measured: _Measured, sampled_at: str) -> StoreBytesView:
    if isinstance(measured, str):
        return StoreBytesView(sampled_at=sampled_at, unavailable_reason=measured)
    return StoreBytesView(bytes=measured, sampled_at=sampled_at)


def _sum(measured: Iterable[_Measured]) -> _Measured:
    total = 0
    for value in measured:
        if isinstance(value, str):
            return value
        total += value
    return total


def _now() -> str:
    return render_iso_timestamp(
        datetime.datetime.now(datetime.UTC).timestamp(), timezone_name="UTC"
    )


def _live_contexts(directory: ContextDirectory) -> tuple[ContextId, ...]:
    return tuple(
        entry.intent.context_id
        for entry in directory.entries
        if entry.phase is ContextProvisioningPhase.READY
    )


class StoreUsageReader:
    """Measure the Instance's store roots off the event loop."""

    def __init__(
        self,
        *,
        instance_root: Path,
        directory: Callable[[], ContextDirectory],
        shared_task_environment_root: Path,
    ) -> None:
        self._instance_root = instance_root
        self._directory = directory
        self._shared_task_environment_root = shared_task_environment_root

    async def context(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        """The Context root's bytes, the sum over its subtree, and its size."""

        directory = self._directory()
        members = (
            context_id,
            *(
                member
                for member in directory.descendant_context_ids(context_id)
                if member in _live_contexts(directory)
            ),
        )
        measured = await to_thread.run_sync(
            lambda: tuple(
                _measure(context_store_root(self._instance_root, member))
                for member in members
            )
        )
        sampled_at = _now()
        return (
            _view(measured[0], sampled_at),
            _view(_sum(measured), sampled_at),
            len(members),
        )

    async def runtime(self) -> RuntimeStorageView:
        contexts = _live_contexts(self._directory())
        cache = instance_cache_root(self._instance_root)

        def measure() -> tuple[_Measured, tuple[tuple[str, _Measured], ...], _Measured]:
            state = _sum(
                _measure(context_store_root(self._instance_root, context_id))
                for context_id in contexts
            )
            roots = (
                tuple(
                    (child.name, _measure(child))
                    for child in sorted(cache.iterdir())
                    if child.is_dir() and not child.is_symlink()
                )
                if cache.is_dir()
                else ()
            )
            return state, roots, _measure(self._shared_task_environment_root)

        state, roots, shared = await to_thread.run_sync(measure)
        sampled_at = _now()
        return RuntimeStorageView(
            state_bytes=_view(state, sampled_at),
            cache_roots=tuple(
                CacheRootUsageView(root=name, usage=_view(measured, sampled_at))
                for name, measured in roots
            ),
            shared_task_environment_bytes=_view(shared, sampled_at),
        )


__all__ = ["StoreUsageReader"]
