"""Recover inbound and outbound Communication obligations from canonical state."""

from dataclasses import dataclass
from typing import Protocol

from perdura.primitive.identities import ContextId


class CommunicationCatchUpPort(Protocol):
    async def catch_up(self, context_id: ContextId) -> None: ...


@dataclass(frozen=True)
class CommunicationCatchUp:
    inbound: CommunicationCatchUpPort
    outbound: CommunicationCatchUpPort

    async def catch_up(self, context_id: ContextId) -> None:
        await self.inbound.catch_up(context_id)
        await self.outbound.catch_up(context_id)
