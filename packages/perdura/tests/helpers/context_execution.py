"""Explicit responsible endpoint fixtures for native invocation admission."""

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.plugin.endpoint import EndpointKind
from perdura.app.context_actor_access import ContextReads
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import ENDPOINT, context_of
from perdura.primitive.identities import ContextId


def responsible_descriptor(context_id: ContextId) -> ContextEndpointDescriptor:
    return ContextEndpointDescriptor(
        kind=EndpointKind.CONTEXT,
        context_id=context_id,
        display_name="Researcher",
        role="Research",
        driver=LlmDriverSpec(description="Research agent"),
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
