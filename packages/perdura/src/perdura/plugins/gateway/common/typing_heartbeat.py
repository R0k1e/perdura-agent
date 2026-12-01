"""Per-chat typing-indicator heartbeat for IM gateway adapters.

Platform typing indicators auto-expire after a few seconds, so showing "bot is
typing" for the whole duration a task is working requires periodic refresh. This
helper owns one refresh task per chat: ``touch`` starts/keeps it alive, ``stop``
ends it when the reply is sent, and a hard ``max_duration`` cap bounds the case
where a task never replies.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from loguru import logger

_DEFAULT_INTERVAL_SECONDS = 4.0
_DEFAULT_MAX_DURATION_SECONDS = 300.0


class TypingHeartbeat:
    def __init__(
        self,
        action: Callable[[str], Awaitable[None]],
        *,
        interval_seconds: float = _DEFAULT_INTERVAL_SECONDS,
        max_duration_seconds: float = _DEFAULT_MAX_DURATION_SECONDS,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError(
                f"TypingHeartbeat: interval_seconds must be positive, got {interval_seconds}"
            )
        self._action = action
        self._interval = interval_seconds
        self._max_duration = max_duration_seconds
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def touch(self, chat_id: str) -> None:
        """Ensure a refresh loop is running for *chat_id* (idempotent)."""
        if not chat_id:
            return
        existing = self._tasks.get(chat_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._run(chat_id), name=f"typing-{chat_id}")
        self._tasks[chat_id] = task
        task.add_done_callback(lambda completed: self._finished(chat_id, completed))

    def _finished(self, chat_id: str, task: asyncio.Task[None]) -> None:
        if self._tasks.get(chat_id) is task:
            self._tasks.pop(chat_id)
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.opt(exception=error).warning(
                    "[typing] heartbeat task failed chat_id={!r}", chat_id
                )

    async def stop(self, chat_id: str) -> None:
        """Stop the refresh loop for *chat_id* (e.g. once a reply is sent)."""
        task = self._tasks.pop(chat_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def stop_all(self) -> None:
        tasks = tuple(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _run(self, chat_id: str) -> None:
        elapsed = 0.0
        while elapsed < self._max_duration:
            try:
                await self._action(chat_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug(
                    f"[typing] heartbeat action failed chat_id={chat_id!r}: "
                    f"{type(exc).__name__}: {exc}"
                )
                return
            await asyncio.sleep(self._interval)
            elapsed += self._interval


__all__ = ["TypingHeartbeat"]
