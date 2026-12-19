from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    WakeAlways,
)
from perdura.kernel.agent.notice.agent_context_assembler import assemble_agent_context
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str


_CONTEXT_BROADCAST_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    wake=WakeAlways(),
)


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def test_assembler_preserves_input_order_across_distinct_presentations() -> None:
    registry = MessageDefinitionRegistry()
    for name in ("test.first", "test.second"):
        target = parse_message_name(name)
        registry.register(
            MessageDefinition(
                name=target,
                scope=MessageScope.CONTEXT,
                payload=_Payload,
                schema_version=SchemaVersion(1),
                reducer=_reduce,
            )
        )

        def project(
            message: Message,
            context: AgentViewContext,
        ) -> AgentVisibleMessageProjection:
            del context
            return AgentVisibleMessageProjection(data=message.data)

        registry.register_presentation(
            target,
            MessagePresentation(projector=project),
            owner=name,
            visibility=_CONTEXT_BROADCAST_VISIBILITY,
        )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    messages = tuple(
        Message(
            meta=MessageMeta(
                id=MessageId(f"message-{index}"),
                name=parse_message_name(name),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:test"),
                ),
                at=OccurredAt(float(index)),
            ),
            data=_Payload(text=name),
        )
        for index, name in enumerate(("test.second", "test.first"), start=1)
    )

    context = assemble_agent_context(
        AgentDefinition(base_instructions=("Act.",)),
        AgentDataPlane(
            context=AgentDataPlaneContext(
                context_id=ContextId("context-1"),
                instructions="Run",
            ),
            skills=(),
            timezone_policy=TimezonePolicy(),
        ),
        tuple((SchemaVersion(1), message) for message in messages),
        definitions,
        MessageGuideContributionRegistry(),
        AgentViewContext(),
    )

    assert tuple(item.meta.message_id for item in context.visible_messages) == tuple(
        message.meta.id for message in messages
    )
