"""Whether one Step's committed decision recorded an exact visible mailbox.

Read by the two boundaries that rebuild a historical mailbox -- the runtime's
own mailbox bindings and the directive builder's reuse of an already-committed
Step's projection -- from the Step's `job.step_prompt` record. The operation is
consulted to identify whether the Step recorded a decision, which requires its
exact prompt mailbox; this read never decodes an `AgentPromptSnapshot`.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationState
from perdura.abi.notice.message_transform import AgentVisibleMessage
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.primitive.identities import OperationId, StepId
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import BaseModel, ConfigDict, model_validator


class StepVisibleMessagesRecording(BaseModel):
    """Whether one Step decision records an exact visible mailbox tuple."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    decision_recorded: bool
    visible_messages: tuple[AgentVisibleMessage, ...] | None

    @model_validator(mode="after")
    def _require_recording_identity(self) -> StepVisibleMessagesRecording:
        if (self.visible_messages is not None) != self.decision_recorded:
            raise ValueError(
                "StepVisibleMessagesRecording: a committed decision requires "
                "its exact visible messages"
            )
        return self


def recorded_step_visible_messages(
    operations: OperationState,
    step_prompts: StepPromptState,
    step_id: StepId,
) -> StepVisibleMessagesRecording:
    """Describe one Step's committed canonical Agent-visible mailbox recording."""

    operation_id = OperationId(
        derive_operation_id(
            step_id=str(step_id),
            operation_ordinal=DECISION_OPERATION_ORDINAL,
        )
    )
    if operations.get(operation_id) is None:
        return StepVisibleMessagesRecording(
            decision_recorded=False,
            visible_messages=None,
        )
    prompt = step_prompts.get(step_id)
    if prompt is None:
        raise ValueError(
            "Recorded Step decision requires its visible mailbox prompt record"
        )
    return StepVisibleMessagesRecording(
        decision_recorded=True,
        visible_messages=prompt.recorded_visible_messages,
    )


__all__ = [
    "StepVisibleMessagesRecording",
    "recorded_step_visible_messages",
]
