"""Explicit responsible endpoint fixtures for native invocation admission."""

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.app.context_actor_access import ContextReads
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
)
from perdura.kernel.communication.reducer import EndpointProjection
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ENDPOINT, context_of
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, OccurredAt


def responsible_descriptor(context_id: ContextId) -> ContextEndpointDescriptor:
    return ContextEndpointDescriptor(
        kind=EndpointKind.CONTEXT,
        context_id=context_id,
        display_name="Researcher",
        role="Research",
        driver=LlmDriverSpec(description="Research agent"),
    )


def bind_responsible(state: ContextState) -> ContextState:
    endpoint_id = context_endpoint_id(state.record.context_id)
    endpoint = CommunicationEndpoint(
        endpoint_id=endpoint_id,
        descriptor=responsible_descriptor(state.record.context_id),
    )
    communication = state.communication.model_copy(
        update={
            "endpoints": (
                *state.communication.endpoints,
                EndpointProjection(endpoint=endpoint, registered_at=OccurredAt(0)),
            )
        }
    )
    return ContextState.model_validate(
        {
            **state.model_dump(mode="python"),
            "record": state.record.model_copy(
                update={"responsible_endpoint_id": endpoint_id}
            ),
            "communication": communication,
        }
    )


async def stored_responsible(
    contexts: ContextReads, context_id: ContextId
) -> ContextEndpointDescriptor:
    """The responsible Endpoint a stored Context records."""

    def question(rows: ContextRows) -> ContextEndpointDescriptor:
        endpoint_id = context_of(rows).responsible_endpoint_id
        held = None if endpoint_id is None else rows.get(ENDPOINT, str(endpoint_id))
        if held is None or not isinstance(
            descriptor := held.endpoint.descriptor, ContextEndpointDescriptor
        ):
            raise ValueError("Context has no responsible endpoint")
        return descriptor

    return await contexts.read(context_id, question)


def read_responsible(state: ContextState) -> ContextEndpointDescriptor:
    endpoint_id = state.record.responsible_endpoint_id
    if endpoint_id is None:
        raise ValueError("Fixture Context has no responsible endpoint")
    descriptor = state.communication.endpoint(endpoint_id).endpoint.descriptor
    if not isinstance(descriptor, ContextEndpointDescriptor):
        raise ValueError("Fixture responsible endpoint is not a Context endpoint")
    return descriptor
