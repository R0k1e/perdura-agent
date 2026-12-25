"""A recorded Step prompt of released history is read only when it is complete."""

from __future__ import annotations

import pytest
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    TimezonePolicy,
)
from perdura.kernel.execution.agent_prompt import AGENT_PROMPT_CONTRACT_VERSION
from perdura.kernel.execution.agent_prompt_segments import StateSegmentForm
from perdura.kernel.execution.step_prompt_record import (
    PromptBlockSize,
    RetainedStateContext,
    StepPromptRecord,
    StepPromptSizes,
    StepPromptTurn,
)
from perdura.primitive.identities import MessageId, StepId

pytestmark = pytest.mark.contract_family("runtime.mailbox")


def _payload() -> dict[str, object]:
    block = PromptBlockSize.of("recorded block")
    state = RetainedStateContext(
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        )
    )
    return StepPromptRecord(
        step_id=StepId("recorded-step"),
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        inbox_message_ids=(MessageId("inbox-1"),),
        visible_messages=[],
        timezone_policy=TimezonePolicy(),
        turn=StepPromptTurn(
            mailbox_content='{"text":"this Step\'s own mailbox"}',
            state_rendered_text="the state it was shown",
            state_form=StateSegmentForm.FULL,
            state_context=state.model_dump(mode="json"),
        ),
        sizes=StepPromptSizes(
            static_prompt=block,
            data_plane=block,
            retained_history=block,
            current_mailbox=block,
            control_plane=block,
            provider_messages=block,
            code_history_section_characters=0,
        ),
        definition_digest="0" * 64,
        replay_retained_calls=True,
    ).model_dump(mode="json")


@pytest.mark.parametrize(
    "field", ["visible_messages", "definition_digest", "replay_retained_calls"]
)
@pytest.mark.parametrize("missing", [True, False])
def test_current_prompt_record_refuses_missing_or_null_capture(
    field: str, missing: bool
) -> None:
    payload = _payload()
    StepPromptRecord.model_validate(payload)
    if missing:
        payload.pop(field)
    else:
        payload[field] = None
    with pytest.raises(ValueError, match=field):
        StepPromptRecord.model_validate(payload)


def test_a_present_recorded_state_requires_its_explicit_form() -> None:
    payload = _payload()
    turn = payload["turn"]
    assert isinstance(turn, dict)
    turn["state_form"] = None
    with pytest.raises(ValueError, match="state"):
        StepPromptRecord.model_validate(payload)
