"""Historical Step inbox records still decode through the retained models."""

from __future__ import annotations

import pytest
from helpers.long_context_history import long_context
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.run.inbox_models import RunInboxFrame
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)

_MESSAGE_NAME = parse_message_name("test.directive_mailbox")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:recorded"),
)


def test_run_inbox_frame_rejects_a_foreign_message_identity() -> None:
    meta = MessageMeta(
        id=MessageId("canonical"),
        name=_MESSAGE_NAME,
        source=_SOURCE,
        at=OccurredAt(1.0),
    )
    with pytest.raises(ValueError, match="Message identity mismatch"):
        RunInboxFrame(
            message_id=MessageId("expected"),
            schema_version=SchemaVersion(1),
            meta=meta,
            payload={"text": "expected"},
        )


def test_context_state_json_round_trip_preserves_recorded_visible_mailbox() -> None:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    (record,) = state.step_prompts.records
    message_id = MessageId("json-message")
    mailbox = (
        AgentVisibleMessage(
            meta=AgentVisibleMessageMeta(
                message_id=message_id,
                name=_MESSAGE_NAME,
                source=_SOURCE,
                authority=MessageAuthority.RUNTIME,
                at="1970-01-01T00:00:01+00:00",
            ),
            data={"text": str(message_id)},
        ),
    )
    # The persisted projection carries the old mailbox on the historical Step.
    historical = record.model_copy(
        update={
            "visible_messages": [message.model_dump(mode="json") for message in mailbox]
        }
    )
    state = state.model_copy(
        update={"step_prompts": StepPromptState(records=(historical,))}
    )

    restored = ContextState.model_validate_json(state.model_dump_json())

    restored_prompt = restored.step_prompts.get(record.step_id)
    assert restored_prompt is not None
    assert restored_prompt.recorded_visible_messages == mailbox
