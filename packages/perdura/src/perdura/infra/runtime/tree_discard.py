"""Discard a tree at once and delete its bytes off the critical path.

`TreeDiscard.discard` renames the tree into the Instance cache's discarded
area and returns; the Host-lifetime task `run` reclaims that area in a worker
thread each time something lands there. Nobody waits for the deletion: a stop
cancels the task, and the next `InstanceCache.open` removes what was left.
"""

from __future__ import annotations

from pathlib import Path

import anyio
from anyio import to_thread
from perdura.infra.runtime.instance_cache import DISCARDED_AREA, InstanceCache

# One pending signal is enough: a pass reclaims the whole area, so a discard
# that finds a pass already pending is covered by it.
_PENDING_PASSES = 1


class TreeDiscard:
    """The Host's one way to remove a whole tree under the Instance root."""

    def __init__(self, cache: InstanceCache, *, instance_root: Path) -> None:
        self._cache = cache
        self._instance_root = instance_root
        self._sender, self._receiver = anyio.create_memory_object_stream[str](
            _PENDING_PASSES
        )

    def discard(self, tree: Path) -> None:
        """Free `tree`'s path now; its bytes are deleted by `run`."""

        key = self._cache.discard(tree, instance_root=self._instance_root)
        try:
            self._sender.send_nowait(key)
        except anyio.WouldBlock:
            return

    async def run(self) -> None:
        """Reclaim the discarded area after each discard, for the Host's life."""

        area = self._cache.area(DISCARDED_AREA)
        async with self._receiver:
            async for _key in self._receiver:
                await to_thread.run_sync(area.reclaim, abandon_on_cancel=True)


__all__ = ["TreeDiscard"]
