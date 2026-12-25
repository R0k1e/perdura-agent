"""Native invalidations resume exact source logs and coalesce global hints."""

from perdura.kernel.actor.log_advance import LogAdvanceSubscription
from perdura.primitive.identities import (
    LogPosition,
)


class TrackedSubscription:
    def __init__(self, inner: LogAdvanceSubscription):
        self.inner = inner
        self.closed = False

    async def receive(self) -> LogPosition:
        return await self.inner.receive()

    async def aclose(self) -> None:
        self.closed = True
        await self.inner.aclose()
