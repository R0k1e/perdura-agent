"""Durable Handle authorities for a resident Context."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.abi.json import JsonValue
from perdura.abi.tool.handle_status import HandleStates, ReferenceState
from perdura.app.context_actor_access import (
    ContextActorAccess,
    ContextRuntimeUnavailableError,
)
from perdura.kernel.execution.handle_authorities import (
    CONTEXT_HANDLE_TYPE,
    DurableControlAuthority,
    DurableControlObservation,
)
from perdura.kernel.execution.handle_recovery import (
    context_state_durable_control_authorities,
)
from perdura.primitive.identities import ContextId


@dataclass(frozen=True)
class UnavailableContextReadsUnknown:
    """An AgentHandle whose Context's owner cannot serve reads as unavailable.

    It states the cause a call through it is refused with. Only without a
    stated cause is its reference unknown: the owner may serve again. The Run
    holding it keeps going either way.
    """

    authority: DurableControlAuthority

    async def observe(
        self, identity: Mapping[str, JsonValue]
    ) -> DurableControlObservation | None:
        try:
            return await self.authority.observe(identity)
        except ContextRuntimeUnavailableError as unavailable:
            context_id = identity.get("context_id")
            if not isinstance(context_id, str):
                raise
            fields = unavailable.agent_handle_fields(ContextId(context_id))
            reference = ReferenceState(fields.pop("reference"))
            return DurableControlObservation(
                data={**identity, **fields},
                states=HandleStates(reference=reference),
            )


def recorded_handle_authorities(
    access: ContextActorAccess,
    context_id: ContextId,
    *,
    user_timezone: str | None,
) -> dict[str, DurableControlAuthority]:
    """The kernel Handle authorities for a resident Context."""

    authorities = context_state_durable_control_authorities(
        access, context_id, user_timezone=user_timezone, messages=access
    )
    return {
        **authorities,
        CONTEXT_HANDLE_TYPE: UnavailableContextReadsUnknown(
            authorities[CONTEXT_HANDLE_TYPE]
        ),
    }
