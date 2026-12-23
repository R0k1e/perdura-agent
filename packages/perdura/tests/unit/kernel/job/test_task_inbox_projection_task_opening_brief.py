"""Opening briefs reach only their Run and never wake it."""

from __future__ import annotations

from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    OTHER_RUN_ID,
    RUN_ID,
    SOURCE,
    state_with_active_step,
    state_with_prior_run,
)
from helpers.historical_step_commands import recorded_empty_opening
from helpers.inbox_eligibility import message_is_inbox_eligible
from perdura.abi.notice.message import Message, MessageMeta
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.inbox_projection import (
    project_run_inbox,
    resolve_run_delivery,
)
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    SchemaVersion,
)


def _brief_message(owner_run_id: RunId) -> Message:
    payload = recorded_empty_opening(owner_run_id)
    return Message(
        meta=MessageMeta(
            id=MessageId(f"brief-{owner_run_id}"),
            name=RUN_OPENING_BRIEF,
            source=SOURCE,
            at=OccurredAt(1.0),
        ),
        data=payload,
    )


def test_the_run_being_admitted_is_eligible() -> None:
    state = state_with_active_step()

    assert message_is_inbox_eligible(
        state,
        run_by_id(state, RUN_ID),
        SchemaVersion(1),
        _brief_message(RUN_ID),
        context_message_registry(),
    )


def test_another_run_in_the_same_context_is_not_eligible() -> None:
    """A Run does not receive another Run's opening facts."""
    state = state_with_prior_run()

    assert not message_is_inbox_eligible(
        state,
        run_by_id(state, OTHER_RUN_ID),
        SchemaVersion(1),
        _brief_message(RUN_ID),
        context_message_registry(),
    )


def test_the_brief_is_delivered_without_being_a_wake() -> None:
    state = state_with_active_step()
    admission = resolve_run_delivery(
        state,
        run_by_id(state, RUN_ID),
        SchemaVersion(1),
        _brief_message(RUN_ID),
        context_message_registry(),
    )

    assert admission is not None
    message = _brief_message(RUN_ID)
    projected = state.model_copy(
        update={
            "inbox": project_run_inbox(
                state,
                position=LogPosition(1),
                schema_version=SchemaVersion(1),
                message=message,
                definitions=context_message_registry(),
            )
        }
    )
    assert not context_input_wakes(
        projected, message.meta.id, context_message_registry(), run_id=RUN_ID
    )
