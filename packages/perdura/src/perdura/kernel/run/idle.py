"""Record the idle observation after the actual Step-exit emission prefix."""

from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.context.reduced_message import finish_context_message
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.execution_identity import derive_run_idle_message_id
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.commands import RecordStepExit
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.kernel.run.messages import RUN_IDLE, RunIdle, StepExitRecorded
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel


def step_idle_reason(
    state: ContextState,
    command: RecordStepExit,
    prefix: tuple[Message, ...],
    definitions: EffectiveMessageDefinitionRegistry,
) -> RunIdleReason | None:
    current: BaseModel = state
    for offset, message in enumerate(prefix, start=1):
        definition = definitions.resolve_current(message.meta.name)
        current = finish_context_message(
            definition.reducer(current, message),
            position=LogPosition(int(state.log_position) + offset),
            schema_version=definition.schema_version,
            message=message,
            definitions=definitions,
        )
    projected = require_closed_frozen_model_instance(
        current, model_type=ContextState, location="run.idle.projected"
    )
    run = run_by_id(projected, command.run_id)
    if run.phase is RunPhase.SUCCEEDED:
        return RunIdleReason.COMPLETED
    if run.phase is RunPhase.PAUSED:
        return RunIdleReason.PAUSED
    if run.phase is RunPhase.WAITING and not next_step_wake_message_ids(
        projected, run, pending_lane_from(definitions), definitions
    ):
        return RunIdleReason.WAITING
    return None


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
