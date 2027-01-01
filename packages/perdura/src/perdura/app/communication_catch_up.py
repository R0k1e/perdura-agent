"""Recover inbound and outbound Communication obligations from canonical state."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.primitive.identities import ContextId, OccurredAt


class InboundCatchUp(Protocol):
    async def catch_up(self, context_id: ContextId) -> object: ...


class OutboundReconciler(Protocol):
    async def reconcile(
        self,
        context_id: ContextId,
        *,
        after_send: Callable[[ContextId], Awaitable[object]],
    ) -> OccurredAt | None: ...


@dataclass(frozen=True)
class CommunicationCatchUp:
    inbound: InboundCatchUp
    outbound: OutboundReconciler

    async def reconcile(self, context_id: ContextId) -> OccurredAt | None:
        await self.inbound.catch_up(context_id)
        # A message kept for the end of one send does not wait for the next.
        return await self.outbound.reconcile(
            context_id, after_send=self.inbound.catch_up
        )
