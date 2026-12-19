"""assemble_agent_context must not crash on resource registration or attachments.

Regression guard for the handle-authority convergence: a context.resource_registered
fact is an internal state event (no agent projection), and a communication
message carrying an attachment projects to the Agent as plain data with a
readable workdir path - without requiring any resource handle binding. Both
paths previously raised in the transform pipeline because no ResourceHandle was
ever a preconstructed binding.

Self-contained: builds a minimal real registry from the production resource and
communication definitions; no spec file, loader, or runtime is required.
"""

from __future__ import annotations

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
    MessagePresentation,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.agent.notice.agent_context_assembler import assemble_agent_context
from perdura.kernel.communication.definitions import communication_message_definitions
from perdura.kernel.communication.message_posted_visibility import (
    MESSAGE_POSTED_VISIBILITY,
)
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    EndpointKind,
    MessageContentKind,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.transform import (
    CommunicationMessagePresentation,
    DurableCommunicationMessageProjection,
    DurableProjectedAttachment,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.resource.commands import (
    RegisterResource,
    decide_register_resource,
)
from perdura.kernel.resource.definitions import resource_message_definitions
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    ResourceStoreLocator,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    SchemaVersion,
)
from pydantic import BaseModel


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _effective_registry():
    registry = MessageDefinitionRegistry()
    for definition in communication_message_definitions(
        _reduce, scope=MessageScope.CONTEXT
    ):
        registry.register(definition)
    presentation = CommunicationMessagePresentation()
    registry.register_presentation(
        MESSAGE_POSTED,
        MessagePresentation(projector=presentation),
        owner="test",
        visibility=MESSAGE_POSTED_VISIBILITY,
    )
    for definition in resource_message_definitions(ResourceScope.CONTEXT, _reduce):
        registry.register(definition)
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return effective


def _context_resource_registered_message() -> Message:
    digest = ResourceDigest("a" * 64)
    record = ResourceRecord(
        resource_id=ResourceId("resource-1"),
        digest=digest,
        size=ByteCount(3),
        media_type=MediaType("text/plain"),
        locator=ResourceStoreLocator(f"sha256/aa/{digest}"),
    )
    return decide_register_resource(
        RegisterResource(
            record=record,
            message_id=MessageId("res-msg"),
            occurred_at=OccurredAt(1.0),
        ),
        ResourceState(scope=ResourceScope.CONTEXT),
        integrity_verified=True,
    )[0]


def _sender_authority_binding() -> EndpointAuthorityBinding:
    context_id = ContextId("context-1")
    return EndpointAuthorityBinding(
        endpoint_id=context_endpoint_id(str(context_id)),
        authority=resolve_endpoint_authority(
            ContextEndpointDescriptor(
                kind=EndpointKind.CONTEXT,
                context_id=context_id,
                display_name="Context",
                role="agent",
                driver=LlmDriverSpec(description="Context endpoint"),
            )
        ),
    )


def _message_with_attachment() -> Message:
    sender = context_endpoint_id("context-1")
    return Message(
        meta=MessageMeta(
            id=MessageId("comm-msg"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=sender,
            ),
            at=OccurredAt(2.0),
            reply_to=None,
        ),
        data=MessagePosted(
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="hi"),
            attachments=(
                ResourceAttachment(
                    resource_id=ResourceId("resource-1"),
                    name="report.txt",
                ),
            ),
            origin=None,
        ),
    )


def _agent_definition() -> AgentDefinition:
    return AgentDefinition(
        base_instructions=("Follow the task contract.",),
    )


def _data_plane() -> AgentDataPlane:
    return AgentDataPlane(
        context=AgentDataPlaneContext(
            context_id=ContextId("context-1"),
            instructions="Read attached resources",
        ),
        skills=(),
        timezone_policy=TimezonePolicy(),
    )


def test_resource_registration_and_attachment_assemble_without_crash() -> None:
    frames = (
        (SchemaVersion(1), _context_resource_registered_message()),
        (SchemaVersion(1), _message_with_attachment()),
    )

    context = assemble_agent_context(
        _agent_definition(),
        _data_plane(),
        frames,
        _effective_registry(),
        MessageGuideContributionRegistry(),
        AgentViewContext(
            endpoint_authorities=(_sender_authority_binding(),),
        ),
    )

    # context.resource_registered is internal: it projects no agent-visible message,
    # so only the communication message survives.
    assert tuple(visible.meta.message_id for visible in context.visible_messages) == (
        MessageId("comm-msg"),
    )

    visible = context.visible_messages[0]
    assert set(visible.model_dump(mode="json")) == {
        "meta",
        "data",
        "guide",
        "memory",
        "media",
    }
    projection = DurableCommunicationMessageProjection.model_validate(visible.data)
    assert isinstance(projection, DurableCommunicationMessageProjection)
    assert projection.attachments == (
        DurableProjectedAttachment(
            name="report.txt",
            path="attachments/resource-1/report.txt",
        ),
    )
