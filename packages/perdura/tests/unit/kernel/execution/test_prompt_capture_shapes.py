"""Current prompt capture decoding and nullable query projections."""

import pytest
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    RetainedStateSegment,
    StateSegmentForm,
)
from pydantic import ValidationError


def _query_snapshot() -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="Current instruction.",
        context_prefix=ContextPrefix(),
        current_state=None,
        retained_turns=(),
        definition_change_pending=False,
        current_mailbox_content="Recorded current input.",
        observation_is_call_result=False,
        current_step_index=None,
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
        namespace_observation=None,
        current_visible_messages=None,
        window_policy=None,
        dashboard_assembly=None,
    )


@pytest.mark.parametrize(
    "field",
    [
        "context_prefix",
        "current_state",
        "definition_change_pending",
        "observation_is_call_result",
        "current_step_index",
        "namespace_observation",
        "current_visible_messages",
        "window_policy",
        "dashboard_assembly",
    ],
)
def test_snapshot_decoder_requires_each_current_capture_key(field: str) -> None:
    payload = _query_snapshot().model_dump(mode="json")
    del payload[field]

    with pytest.raises(ValidationError):
        AgentPromptSnapshot.model_validate(payload)


def test_snapshot_decoder_requires_a_current_definition_prefix() -> None:
    payload = _query_snapshot().model_dump(mode="json")
    payload["context_prefix"] = None

    with pytest.raises(ValidationError):
        AgentPromptSnapshot.model_validate(payload)


@pytest.mark.parametrize("field", ["form", "full_sections"])
def test_current_state_decoder_requires_its_form_and_complete_baseline(
    field: str,
) -> None:
    payload = CurrentState(
        form=StateSegmentForm.FULL,
        full_sections=(),
    ).model_dump(mode="json")
    del payload[field]

    with pytest.raises(ValidationError):
        CurrentState.model_validate(payload)


def test_retained_state_decoder_requires_its_recorded_form() -> None:
    payload = RetainedStateSegment(
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        form=StateSegmentForm.FULL,
    ).model_dump(mode="json")
    del payload["form"]

    with pytest.raises(ValidationError):
        RetainedStateSegment.model_validate(payload)


def test_explicit_unavailable_query_projections_render_current_plain_text() -> None:
    snapshot = AgentPromptSnapshot.model_validate(
        _query_snapshot().model_dump(mode="json")
    )

    assert snapshot.data_plane_sections == ()
    assert tuple(message.content for message in snapshot.provider_messages) == (
        "Current instruction.",
        "Recorded current input.",
    )
