"""A responsible endpoint is owned by its durable Context, independent of Runs."""

import pytest
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    parse_endpoint_id,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ContextEndpointDescriptor,
    resolve_endpoint_authority,
)
from perdura.primitive.identities import ContextId


def test_context_endpoint_retains_exact_opaque_context_identity_and_agent_authority():
    owner = ContextId("opaque:context/../identifier")
    endpoint = CommunicationEndpoint(
        endpoint_id=context_endpoint_id(owner),
        descriptor=ContextEndpointDescriptor(
            kind=EndpointKind.CONTEXT,
            context_id=owner,
            display_name="Researcher",
            role="Research",
            driver=LlmDriverSpec(description="Research agent"),
        ),
    )
    parsed = parse_endpoint_id(endpoint.endpoint_id)
    assert parsed.context_id == owner
    assert resolve_endpoint_authority(endpoint.descriptor) is MessageAuthority.AGENT
    with pytest.raises(ValueError):
        CommunicationEndpoint(
            endpoint_id=endpoint.endpoint_id,
            descriptor=endpoint.descriptor.model_copy(
                update={"context_id": ContextId("foreign")}
            ),
        )
