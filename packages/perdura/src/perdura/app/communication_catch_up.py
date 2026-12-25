"""Recover inbound and outbound Communication obligations from canonical state."""

from dataclasses import dataclass
from typing import Protocol

from perdura.primitive.identities import ContextId, OccurredAt


class InboundCatchUp(Protocol):
    async def catch_up(self, context_id: ContextId) -> None: ...


class OutboundReconciler(Protocol):
    async def reconcile(self, context_id: ContextId) -> OccurredAt | None: ...


@dataclass(frozen=True)
class CommunicationCatchUp:
    inbound: InboundCatchUp
    outbound: OutboundReconciler

    async def reconcile(self, context_id: ContextId) -> OccurredAt | None:
        await self.inbound.catch_up(context_id)
        return await self.outbound.reconcile(context_id)
