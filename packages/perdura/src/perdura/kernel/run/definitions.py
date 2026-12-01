"""Canonical Context-owned execution command and Message registration."""

from __future__ import annotations

from functools import partial

from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import (
    WORK_WAIT_CONDITION_FAILED,
    WORK_WAIT_REPLY_REFUSED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
)
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.command_decision import decide_run_command
from perdura.kernel.run.commands import (
    CancelRun,
    FailRun,
    PauseRun,
    RecordStepExit,
    RecoverInterruptedStep,
    RunCommand,
    StartRun,
    StartStep,
)
from perdura.kernel.run.inbox_lane import (
    pending_lane_from,
)
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunChanged,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.reducer import reduce_run_message
from perdura.primitive.identities import CommandName, SchemaVersion
from pydantic import BaseModel

START_RUN = CommandName("run.start")
START_STEP = CommandName("run.start_step")
RECORD_STEP_EXIT = CommandName("run.record_step_exit")
CANCEL_RUN = CommandName("run.cancel")
PAUSE_RUN = CommandName("run.pause")
FAIL_RUN = CommandName("run.fail")
RECOVER_INTERRUPTED_STEP = CommandName("run.recover_interrupted_step")


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    if not isinstance(data, RunCommand) or not isinstance(state, ContextState):
        return False
    return (
        data.context_id == state.record.context_id
        and state.run_position(data.run_id) is not None
    )


def run_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=reduce_run_message,
        )
        for name, payload in (
            (RUN_STARTED, RunStarted),
            (RUN_FAILED, RunChanged),
            (RUN_CANCEL_REQUESTED, RunChanged),
            (RUN_PAUSE_REQUESTED, RunChanged),
            (STEP_STARTED, StepStarted),
            (STEP_EXIT_RECORDED, StepExitRecorded),
        )
    )


def run_command_definitions(
    execution_config: StepExecutionConfig,
    *,
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[CommandDefinition, ...]:
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=model,
            fingerprint_projector=default_fingerprint_projector(model),
            authorizer=_authorize,
            decision=partial(
                decide_run_command,
                execution_config=execution_config,
                pending_lane=pending_lane_from(message_definitions),
                message_definitions=message_definitions,
            ),
            emitted_message_names=(
                message,
                STEP_CHECK_RECEIPT,
                WORK_WAIT_RESOLVED,
                WORK_WAIT_REPLY_REFUSED,
                SCHEDULE_CANCELLED,
                SCHEDULE_REGISTERED,
                CONTEXT_CHANGED,
            )
            if model in (RecordStepExit, RecoverInterruptedStep)
            else (
                message,
                WORK_WAIT_RESOLVED,
                WORK_WAIT_REPLY_REFUSED,
                WORK_WAIT_CONDITION_FAILED,
                SCHEDULE_CANCELLED,
                CONTEXT_CHANGED,
            )
            if model is StartStep
            else (message, STEP_EXIT_RECORDED)
            if model in (FailRun, CancelRun)
            else (message, RUN_OPENING_BRIEF)
            if model is StartRun
            else (message,),
        )
        for name, model, message in (
            (START_RUN, StartRun, RUN_STARTED),
            (START_STEP, StartStep, STEP_STARTED),
            (RECORD_STEP_EXIT, RecordStepExit, STEP_EXIT_RECORDED),
            (CANCEL_RUN, CancelRun, RUN_CANCEL_REQUESTED),
            (PAUSE_RUN, PauseRun, RUN_PAUSE_REQUESTED),
            (FAIL_RUN, FailRun, RUN_FAILED),
            (RECOVER_INTERRUPTED_STEP, RecoverInterruptedStep, STEP_EXIT_RECORDED),
        )
    )
