"""Seed the exact old admission facts without registering their writers in the Host."""

from __future__ import annotations

from contextlib import contextmanager
from functools import partial
from unittest.mock import patch

from perdura.abi.execution.reference_input import (
    StepReferenceAvailable,
    StepReferenceInput,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.definitions import context_command_definitions
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.capability_listing import RunBoundCapabilityListing
from perdura.kernel.execution.code_history_compaction import CodeHistoryCompactionPlan
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    RunOpeningBrief,
)
from perdura.kernel.execution.opening_statement import RunOpeningBriefStatement
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.legacy.runs import run_by_id, run_position
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.command_decision import decide_run_command
from perdura.kernel.run.commands import RecordStepExit, RunCommand
from perdura.kernel.run.decision_support import (
    PreparedRunDecision,
    RunDecisionServices,
    prepare_run_message,
)
from perdura.kernel.run.definitions import run_command_definitions
from perdura.kernel.run.inbox_lane import (
    next_step_wake_message_ids,
    pending_inbox_ids_for_mode,
    pending_lane_from,
)
from perdura.kernel.run.messages import (
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunStarted,
    StepStarted,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    MessageId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field

START_RUN = CommandName("run.start")
START_STEP = CommandName("run.start_step")
# The old Step exit writer. The Host decides recovered Step exits internally
# and never registers this name; only a seed Host here writes it.
RECORD_STEP_EXIT = CommandName("run.record_step_exit")


class RunOpeningFacts(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    capabilities: RunBoundCapabilityListing = Field(
        default_factory=RunBoundCapabilityListing
    )


class StartRun(RunCommand):
    opening_facts: RunOpeningFacts | None = None
    opening_brief_message_ids: tuple[MessageId, ...] | None = None


class StartStep(RunCommand):
    step_id: StepId
    seq: StepSeq
    attempt: AttemptOrdinal
    inbox_message_ids: tuple[MessageId, ...]
    wake_message_ids: tuple[MessageId, ...] = ()
    mode: StepMode = StepMode.NORMAL
    retained_turn_window: RetainedTurnWindow | None = None
    code_history_compaction: CodeHistoryCompactionPlan | None = None
    reference_inputs: tuple[StepReferenceInput, ...] = ()


def opening_brief_message_ids(command_id: CommandId) -> tuple[MessageId, ...]:
    """Five IDs were reserved even when only the default workdir fact existed."""
    return tuple(derive_message_id(command_id, index) for index in range(1, 6))


def recorded_empty_opening(run_id: RunId) -> RunOpeningBrief:
    return RunOpeningBrief(
        run_id=run_id,
        statements=(
            RunOpeningBriefStatement(
                contributor_id="workdir",
                statement="me.workspace currently has no listed paths.",
            ),
        ),
    )


def _opening_messages(command: StartRun, state: ContextState) -> tuple[Message, ...]:
    run = run_by_id(state, command.run_id)
    if run.phase is not RunPhase.QUEUED or run.attempt is not None:
        if (
            command.opening_facts is not None
            or command.opening_brief_message_ids is not None
        ):
            raise ValueError("A resumed historical Run carries no new opening brief")
        return ()
    if (
        command.opening_facts != RunOpeningFacts()
        or not command.opening_brief_message_ids
    ):
        raise ValueError("The historical fixture seeds the default old opening fact")
    brief = recorded_empty_opening(command.run_id)
    if any(
        RunOpeningBrief.model_validate(frame.payload).statements == brief.statements
        for frame in state.inbox.frames
        if frame.meta.name == RUN_OPENING_BRIEF
    ):
        return ()
    return (
        Message(
            meta=MessageMeta(
                id=command.opening_brief_message_ids[0],
                name=RUN_OPENING_BRIEF,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:context:run"),
                ),
                at=command.occurred_at,
                caused_by=None,
            ),
            data=brief,
        ),
    )


def decide_start_run(
    data: StartRun, context: ContextState, services: RunDecisionServices
) -> PreparedRunDecision:
    del services
    return prepare_run_message(
        data,
        context,
        RUN_STARTED,
        RunStarted(run_id=data.run_id),
        trailing_messages=_opening_messages(data, context),
    )


def _step_work_scope(
    context: ContextState, step: StepProjection
) -> tuple[WorkItemId, ...]:
    if step.mode is not StepMode.NORMAL:
        return ()
    step_ids = run_by_id(context, step.run_id).step_ids
    latest = context.step(step_ids[-1]) if step_ids else None
    for identity in step.wake_message_ids:
        frame = context.inbox.frame(identity)
        if not (
            latest is not None
            and frame.meta.name == STEP_REPORT
            and frame.meta.caused_by == latest.terminal_message_id
        ):
            return ()

    # A Step with no independent wake continues the preceding Step's scope
    # only while that scope is still active.
    if latest is not None:
        return tuple(
            item_id
            for item_id in latest.work_item_ids
            if context.work.require(item_id).phase is WorkPhase.ACTIVE
        )
    return ()


def _decide_start(
    data: BaseModel,
    state: BaseModel,
    *,
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[Message, ...]:
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="historical.run.command.state"
    )
    try:
        if isinstance(data, StartRun):
            decision = prepare_run_message(
                data,
                context,
                RUN_STARTED,
                RunStarted(run_id=data.run_id),
                trailing_messages=_opening_messages(data, context),
            )
        elif isinstance(data, StartStep):
            run = run_by_id(context, data.run_id)
            lane = pending_lane_from(message_definitions)
            expected = pending_inbox_ids_for_mode(context, run, data.mode, lane)
            expected_wake = next_step_wake_message_ids(
                context, run, lane, message_definitions
            )
            if (
                data.inbox_message_ids != expected
                or data.wake_message_ids != expected_wake
            ):
                raise ValueError(
                    "Step inputs must equal the exact committed pending lane"
                )
            if tuple(item.reference_id for item in data.reference_inputs) != tuple(
                item.reference_id for item in context.references
            ):
                raise ValueError(
                    "Step references must cover its exact Context reference inputs"
                )
            for binding, reference in zip(
                data.reference_inputs, context.references, strict=True
            ):
                if (
                    binding.source_context_id != reference.source_context_id
                    or binding.export_id != reference.export_id
                    or binding.label != reference.label
                ):
                    raise ValueError("Step reference binding belongs to another source")
                if (
                    isinstance(binding, StepReferenceAvailable)
                    and reference.version is not None
                    and binding.version != reference.version
                ):
                    raise ValueError(
                        "Pinned reference input must use its exact version"
                    )
            step = StepProjection(
                context_id=data.context_id,
                run_id=data.run_id,
                step_id=data.step_id,
                seq=data.seq,
                attempt=data.attempt,
                started_message_id=data.message_id,
                started_at=data.occurred_at,
                inbox_message_ids=data.inbox_message_ids,
                wake_message_ids=data.wake_message_ids,
                mode=data.mode,
                retained_turn_window=data.retained_turn_window,
                code_history_compaction=data.code_history_compaction,
                reference_inputs=data.reference_inputs,
            )
            scoped = step.model_copy(
                update={"work_item_ids": _step_work_scope(context, step)}
            )
            decision = prepare_run_message(
                data, context, STEP_STARTED, StepStarted(step=scoped)
            )
        else:
            raise TypeError(
                "Only historic Run and Step admissions belong to this fixture"
            )
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error
    return (decision.message, *decision.trailing_messages)


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return (
        isinstance(data, (StartRun, StartStep))
        and isinstance(state, ContextState)
        and data.context_id == state.record.context_id
        and run_position(state, data.run_id) is not None
    )


def historical_start_definitions(
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[CommandDefinition, ...]:
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=model,
            fingerprint_projector=default_fingerprint_projector(model),
            authorizer=_authorize,
            decision=partial(_decide_start, message_definitions=message_definitions),
            emitted_message_names=emits,
        )
        for name, model, emits in (
            (START_RUN, StartRun, (RUN_STARTED, RUN_OPENING_BRIEF)),
            (START_STEP, StartStep, (STEP_STARTED,)),
        )
    )


def _authorize_step_exit(data: BaseModel, state: BaseModel) -> bool:
    return (
        isinstance(data, RecordStepExit)
        and isinstance(state, ContextState)
        and data.context_id == state.record.context_id
        and run_position(state, data.run_id) is not None
    )


def historical_step_exit_definition(
    execution_config: ExecutionConfig,
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> CommandDefinition:
    """The old Step exit writer, deciding through the Host's own Run rules."""
    return CommandDefinition(
        name=RECORD_STEP_EXIT,
        actor_scope=ActorScope.CONTEXT,
        input_model=RecordStepExit,
        fingerprint_projector=default_fingerprint_projector(RecordStepExit),
        authorizer=_authorize_step_exit,
        decision=partial(
            decide_run_command,
            execution_config=execution_config,
            pending_lane=pending_lane_from(message_definitions),
            message_definitions=message_definitions,
        ),
        emitted_message_names=(
            STEP_EXIT_RECORDED,
            STEP_CHECK_RECEIPT,
            SCHEDULE_CANCELLED,
            SCHEDULE_REGISTERED,
            CONTEXT_CHANGED,
        ),
    )


def historical_run_command_definitions(
    execution_config: ExecutionConfig,
    *,
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[CommandDefinition, ...]:
    return (
        *run_command_definitions(
            execution_config, message_definitions=message_definitions
        ),
        historical_step_exit_definition(execution_config, message_definitions),
        *historical_start_definitions(message_definitions),
    )


def historical_context_command_definitions(
    execution_config: ExecutionConfig,
    *,
    message_definitions: EffectiveMessageDefinitionRegistry,
    **kwargs,
) -> tuple[CommandDefinition, ...]:
    return (
        *context_command_definitions(
            execution_config, message_definitions=message_definitions, **kwargs
        ),
        historical_step_exit_definition(execution_config, message_definitions),
        *historical_start_definitions(message_definitions),
    )


@contextmanager
def historical_step_writes():
    """Only the seed Host knows these commands; its native replacement never does."""
    with patch(
        "perdura.infra.runtime.context_artifacts.context_command_definitions",
        historical_context_command_definitions,
    ):
        yield
