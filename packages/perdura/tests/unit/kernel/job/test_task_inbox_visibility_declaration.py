"""VISIBILITY-DECLARATION-001/003/005: an undecided audience is unrepresentable.

`message_is_inbox_eligible` used to end in an unconditional `return True`,
then in a name-keyed switchboard that raised for a presentable kind nobody had
decided about. Both were runtime answers to a registration that stated only
half a contract. A presentation now carries its visibility declaration as a
required field, so the state those mechanisms guarded -- a Message registered
for projection with no decision about who receives it -- cannot be built.

The native Context change cases below prove the required declaration keeps
a Context change out of the Inbox: it is told where it is shown.
"""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import RUN_ID, state_with_active_step
from helpers.inbox_eligibility import message_is_inbox_eligible
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessagePresentation,
    MessagePresentationRegistration,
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
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.definition_registry import (
    MessageDefinitionRegistry,
)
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


def test_a_visibility_cannot_be_registered_without_its_declaration() -> None:
    registry = MessageDefinitionRegistry()

    with pytest.raises(TypeError, match="visibility"):
        registry.register_visibility(  # ty: ignore[missing-argument]
            _UNDECLARED_NAME,
            owner="test.undeclared-kind",
        )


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


def test_a_context_change_is_no_input_of_its_context() -> None:
    """A Context mount change is told where it is shown, not as an input."""

    definitions = context_message_registry()
    message = _context_changed(
        (ContextMetadataChangeLine(),),
        message_id="context-changed-mount-1",
    )
    started = state_with_active_step()

    eligible = message_is_inbox_eligible(
        started,
        run_by_id(started, RUN_ID),
        SchemaVersion(1),
        message,
        definitions,
    )

    assert eligible is False
    assert definitions.resolve_visibility(CONTEXT_CHANGED).inbox is False
    assert definitions.has_visibility(CONTEXT_CHANGED)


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
        run_by_id(state, RUN_ID),
        SchemaVersion(1),
        message,
        definitions,
    )

    assert eligible is False
    # Work lifecycle facts reach the Context through the native Context change.
    assert not definitions.has_visibility(WORK_CREATED)
