"""Process-owned preparation shared by callers on independent event loops."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable, Hashable
from concurrent.futures import Future


class ConcurrentPreparation[Key: Hashable, Value]:
    """Publish complete values and join one attempt per resource identity.

    The initiating caller owns the work. Cancelling a waiter leaves that work
    alone; cancelling the owner releases its joiners with the same failure.
    Failed attempts are removed so a later invocation can retry.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._attempts: dict[Key, Future[Value]] = {}

    def publish(self, key: Key, value: Value) -> None:
        """Remember a value already prepared by the resource's build owner."""

        with self._lock:
            existing = self._attempts.get(key)
            if existing is not None:
                if not existing.done():
                    raise ValueError("cannot publish over an in-flight preparation")
                return
            completed: Future[Value] = Future()
            completed.set_result(value)
            self._attempts[key] = completed

    async def resolve(
        self,
        key: Key,
        prepare: Callable[[], Awaitable[Value]],
        *,
        retain: Callable[[Value], bool] | None = None,
    ) -> Value:
        with self._lock:
            pending = self._attempts.get(key)
            owns_attempt = pending is None
            if pending is None:
                pending = Future()
                self._attempts[key] = pending
        if not owns_attempt:
            if pending.done():
                return pending.result()
            return await asyncio.shield(asyncio.wrap_future(pending))
        try:
            value = await prepare()
            keep = retain is None or retain(value)
        except BaseException as error:
            with self._lock:
                pending.set_exception(error)
                del self._attempts[key]
            raise
        with self._lock:
            pending.set_result(value)
            if not keep:
                del self._attempts[key]
        return value


__all__ = ["ConcurrentPreparation"]
