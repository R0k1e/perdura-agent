"""Native Context prompt records retain Step facts without copying its history."""

from __future__ import annotations

import pytest
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    AgentGenerationTurn,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.step_prompt_record import (
    StepPromptRecord,
    derive_step_prompt_record,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.primitive.identities import (
    MessageId,
    StepId,
    StepSeq,
)

_FRONT = "static front " * 4000
_OPERATION = ActorStatePartition.CONTEXT_OPERATION.value
_PROMPT = ActorStatePartition.CONTEXT_STEP_PROMPT.value
_DEFINITION = ActorStatePartition.CONTEXT_PROMPT_DEFINITION.value


def _retained_turn(index: int) -> AgentGenerationTurn:
    return AgentGenerationTurn(
        step_id=StepId(f"prior-step-{index}"),
        step_index=StepSeq(index),
        mailbox_content=f'{{"text":"prior mailbox {index}"}}',
        completion=None,
    )


def _snapshot(*, window: int) -> AgentPromptSnapshot:
    """One recorded prompt carrying a retained window of `window` turns."""

    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        dashboard_assembly=None,
        current_step_index=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=_FRONT,
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "context",
                    "title": "Context",
                    "body": _FRONT,
                    "placement": SectionPlacement.DEFINITION,
                },
            ),
        ),
        retained_turns=tuple(_retained_turn(index) for index in range(window)),
        current_mailbox_content='{"text":"this Step\'s own mailbox"}',
        current_inbox_message_ids=(MessageId("inbox-1"),),
        current_visible_messages=(),
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        timezone_policy=TimezonePolicy(),
    )


@pytest.mark.parametrize(
    "field", ["visible_messages", "definition_digest", "replay_retained_calls"]
)
@pytest.mark.parametrize("missing", [True, False])
def test_current_prompt_record_refuses_missing_or_null_capture(
    field: str, missing: bool
) -> None:
    record = derive_step_prompt_record(
        _snapshot(window=0), step_id=StepId("recorded-step")
    )
    payload = record.model_dump(mode="json")
    if missing:
        payload.pop(field)
    else:
        payload[field] = None
    with pytest.raises(ValueError, match=field):
        StepPromptRecord.model_validate(payload)


def test_a_present_recorded_state_requires_its_explicit_form() -> None:
    record = derive_step_prompt_record(
        _snapshot(window=0), step_id=StepId("recorded-step")
    )
    payload = record.model_dump(mode="json")
    payload["turn"]["state_form"] = None
    with pytest.raises(ValueError, match="state"):
        StepPromptRecord.model_validate(payload)


@pytest.mark.parametrize(
    "field",
    [
        "current_visible_messages",
        "context_prefix",
        "window_policy",
        "namespace_observation",
        "current_state",
    ],
)
def test_new_record_derivation_refuses_incomplete_snapshot_capture(field: str) -> None:
    snapshot = _snapshot(window=0).model_copy(update={field: None})
    with pytest.raises(ValueError):
        derive_step_prompt_record(snapshot, step_id=StepId("recorded-step"))


pytestmark = pytest.mark.contract_family("runtime.mailbox")
