"""Give saved work a bounded opening window under its Host's supervision."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Final

import anyio
from anyio.abc import TaskGroup
from loguru import logger
from perdura.abi.plugin.provider_stream_liveness import (
    ends_with_provider_stop,
    provider_stop_marked,
)

RECOVERY_OPENING_SECONDS: Final = 5.0


@dataclass(frozen=True)
class StartupRecovery:
    """Share one opening window across the owners in a recovery pass.

    A slow owner keeps its original attempt. Only its opener stops waiting.
    The Host cancels the task before releasing the services it uses.
    """

    tasks: TaskGroup
    deadline: float = field(
        default_factory=lambda: anyio.current_time() + RECOVERY_OPENING_SECONDS
    )

    async def start(self, owner: str, operation: Callable[[], Awaitable[None]]) -> None:
        if provider_stop_marked():
            return
        finished = anyio.Event()
        errors: list[Exception] = []
        opener_left = False

        async def recover() -> None:
            try:
                with ends_with_provider_stop() as stop:
                    if not stop.cancel_called:
                        await operation()
            except Exception as error:
                if opener_left:
                    logger.error(
                        "[startup-recovery] owner={} exception_type={}",
                        owner,
                        type(error).__qualname__,
                    )
                else:
                    errors.append(error)
            finally:
                finished.set()

        self.tasks.start_soon(recover)
        with anyio.CancelScope(deadline=self.deadline):
            await finished.wait()
        opener_left = not finished.is_set()
        if errors:
            raise errors[0]


__all__ = ["RECOVERY_OPENING_SECONDS", "StartupRecovery"]
