"""Native Context facts use the existing single presentation registry."""

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)


def test_native_catalog_closes_with_run_step_and_event_presentations() -> None:
    registry = MessageDefinitionRegistry()
    guides = MessageGuideContributionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=guides,
        additional_presentations=(),
    )
    registry.close()
    assert registry.is_closed
    assert registry.resolve_current(MESSAGE_POSTED).name == MESSAGE_POSTED
    assert registry.resolve_presentation(MESSAGE_POSTED)
    assert tuple(
        item.contribution.contributor_id for item in guides.resolve(MESSAGE_POSTED)
    ) == (
        "channel-route",
        "requester-instruction-reconcile",
    )
    for metadata_name in (CONTEXT_OPENED, CONTEXT_METADATA_CHANGED):
        assert guides.resolve(metadata_name) == ()
    assert registry.has_presentation(CONTEXT_METADATA_CHANGED)
    for name in (EVENT_FIRED, RUN_OPENING_BRIEF, STEP_REPORT):
        assert registry.has_presentation(name)

    settlement = Message(
        meta=MessageMeta(
            id=MessageId("settled"),
            name=CODE_RUN_SETTLED,
            at=OccurredAt(1),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
        ),
        data=CodeRunSettlement(
            claim=CodeRunClaim(
                code_run_id=CodeRunId("code"),
                context_id=ContextId("agent"),
                claim_id=MessageId("claim"),
            ),
            outcome=CodeRunOutcome.SUCCEEDED,
            value_excerpt="42",
        ),
    )
    presentation = registry.resolve_presentation(CODE_RUN_SETTLED)
    projection = presentation.projector(
        settlement, AgentViewContext(viewer_role=AgentRole.PERSONAL)
    )
    assert projection.data == {
        "outcome": "succeeded",
        "detail": "",
        "decision": None,
        "value_excerpt": "42",
        "stdout_tail": "",
        "stderr_tail": "",
        "traceback": None,
    }
