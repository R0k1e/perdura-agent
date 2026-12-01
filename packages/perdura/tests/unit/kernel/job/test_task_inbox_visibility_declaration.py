"""VISIBILITY-DECLARATION-001/003/005: an undecided audience is unrepresentable.

`message_is_inbox_eligible` used to end in an unconditional `return True`,
then in a name-keyed switchboard that raised for a presentable kind nobody had
decided about. Both were runtime answers to a registration that stated only
half a contract. A presentation now carries its visibility declaration as a
required field, so the state those mechanisms guarded -- a Message registered
for projection with no decision about who receives it -- cannot be built.

The native Context change cases below prove the required declaration reaches
the Run inbox through the Context's observation lane.
"""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import RUN_ID, state_with_active_step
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
    MessagePresentationRegistration,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    OwnRunAudience,
    WakeAlways,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    ContextChangeLine,
    ContextMetadataChangeLine,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.work.messages import WORK_CREATED
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryError,
    MessageDefinitionRegistry,
)
from perdura.kernel.run.inbox_projection import message_is_inbox_eligible
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, ValidationError

_UNDECLARED_NAME = parse_message_name("test.control_plane_fact_with_no_audience")


class _UndeclaredFact(BaseModel):
    """A closed, frozen payload standing in for a forgotten control-plane kind."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    note: str


class _UndeclaredPresentation:
    """A presentation that would admit the Message if eligibility let it through."""

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection | None:
        del message, context
        return AgentVisibleMessageProjection(data={"note": "should never be seen"})


def test_a_registration_cannot_be_built_without_a_visibility_declaration() -> None:
    with pytest.raises(ValidationError) as failure:
        MessagePresentationRegistration(  # ty: ignore[missing-argument]
            target=_UNDECLARED_NAME,
            presentation=MessagePresentation(projector=_UndeclaredPresentation()),
        )

    missing_fields = {
        error["loc"][0]
        for error in failure.value.errors()
        if error["type"] == "missing"
    }
    assert missing_fields == {"visibility"}


def test_a_presentation_cannot_be_registered_without_a_visibility_declaration() -> None:
    registry = MessageDefinitionRegistry()

    with pytest.raises(TypeError, match="visibility"):
        registry.register_presentation(  # ty: ignore[missing-argument]
            _UNDECLARED_NAME,
            MessagePresentation(projector=_UndeclaredPresentation()),
            owner="test.undeclared-kind",
        )


def test_a_declaration_naming_a_field_the_payload_lacks_is_refused_at_close() -> None:
    """The one way a string field name could still be wrong.

    An audience reads a payload attribute by name. Checking it where the
    registry closes is what keeps a typo from becoming a `ValueError` inside a
    Job command transaction the first time such a Message is committed.
    """

    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=_UNDECLARED_NAME,
            scope=MessageScope.CONTEXT,
            payload=_UndeclaredFact,
            schema_version=SchemaVersion(1),
            reducer=_no_state_authority,
        )
    )
    registry.register_presentation(
        _UNDECLARED_NAME,
        MessagePresentation(projector=_UndeclaredPresentation()),
        owner="test.undeclared-kind",
        visibility=MessageVisibility(
            audience=OwnRunAudience(field="task_id"),
            wake=WakeAlways(),
        ),
    )

    with pytest.raises(DefinitionRegistryError, match="does not have"):
        registry.close()


def _context_changed(
    lines: tuple[ContextChangeLine, ...], *, message_id: str
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=CONTEXT_CHANGED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:fixture"),
            ),
            at=OccurredAt(1.0),
        ),
        data=ContextChanged(lines=lines),
    )


def _no_state_authority(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def test_a_context_change_is_visible_to_the_context_run() -> None:
    """A Context mount change remains visible without waking the Run."""

    definitions = context_message_registry()
    message = _context_changed(
        (ContextMetadataChangeLine(),),
        message_id="context-changed-mount-1",
    )
    started = state_with_active_step()

    eligible = message_is_inbox_eligible(
        started,
        started.run(RUN_ID),
        SchemaVersion(1),
        message,
        definitions,
    )

    assert eligible is True
    assert isinstance(
        definitions.resolve_visibility(CONTEXT_CHANGED).audience,
        ContextBroadcastAudience,
    )
    assert definitions.has_presentation(CONTEXT_CHANGED)


def test_a_work_item_lifecycle_fact_is_not_eligible_for_another_context() -> None:
    """WorkItem change lines are admitted only to their owner Context."""

    definitions = context_message_registry()
    message = _context_changed(
        (
            WorkChangeLine(
                transition=WorkChangeTransition.CREATED,
                goal="do the thing",
                owner_context_id=ContextId("other-context"),
            ),
        ),
        message_id="context-changed-work-created-1",
    )
    state = state_with_active_step()

    eligible = message_is_inbox_eligible(
        state,
        state.run(RUN_ID),
        SchemaVersion(1),
        message,
        definitions,
    )

    assert eligible is False
    # Work lifecycle facts reach the Run through the native Context change.
    assert not definitions.has_presentation(WORK_CREATED)
