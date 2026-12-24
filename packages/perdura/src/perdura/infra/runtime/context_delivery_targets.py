"""Read what a delivery's transport is prepared from, without a Context's history.

A delivery record and the Context that owns its transport configuration are
current partitions, so both are read from each owner's current view: preparing
a transport never loads a Context's Messages or Steps.
"""

from __future__ import annotations

from perdura.app.context_runtime_queries import ContextCurrentPort
from perdura.app.context_transport_preparation import ContextDeliveryTarget
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, DeliveryId


class ContextDeliveryTargets:
    """The delivery targets and transport owners of running Contexts."""

    def __init__(self, contexts: ContextCurrentPort) -> None:
        self._contexts = contexts

    async def delivery_target(
        self, context_id: ContextId, delivery_id: DeliveryId
    ) -> ContextDeliveryTarget:
        state = await self._contexts.current(context_id)
        return ContextDeliveryTarget(
            state=state, target=state.delivery.require(delivery_id).provider_target
        )

    async def transport_owner(self, context_id: ContextId) -> ContextState:
        return await self._contexts.current(context_id)


__all__ = ["ContextDeliveryTargets"]
