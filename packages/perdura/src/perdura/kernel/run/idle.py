"""Record the idle observation after the actual Step-exit emission prefix."""

from perdura.abi.notice.message import (
    Message,
)
from perdura.kernel.execution.execution_identity import derive_run_idle_message_id
from perdura.kernel.run.messages import RUN_IDLE, RunIdle, StepExitRecorded


def run_idle_view(message: Message) -> Message | None:
    payload = message.data
    if not isinstance(payload, StepExitRecorded) or payload.idle is None:
        return None
    return Message(
        meta=message.meta.model_copy(
            update={
                "id": derive_run_idle_message_id(message.meta.id),
                "name": RUN_IDLE,
                "reply_to": None,
                "caused_by": message.meta.id,
            }
        ),
        data=RunIdle(
            context_id=payload.context_id,
            run_id=payload.run_id,
            step_id=payload.step_id,
            reason=payload.idle,
        ),
    )
