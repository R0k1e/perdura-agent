"""Work Message and Command definitions for the owning Job registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.plugin.events import WorkItemEventPhase, WorkItemEventValue
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.events.commands import work_item_event_fires
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    FIRE_WORK_DEADLINE,
    RECORD_REPLY_REFUSAL,
    REGISTER_WORK_WAIT,
    RESOLVE_WORK_WAIT,
    START_WORK,
    UPDATE_WORK,
    WITHDRAW_WORK_WAIT,
    decide_cancel,
    decide_complete,
    decide_create,
    decide_start,
    decide_update,
)
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_MESSAGE_DEFINITION_HISTORY,
    WORK_STARTED,
    WORK_UPDATED,
    WORK_WAIT_DEADLINE_NOTICED,
    WORK_WAIT_REGISTERED,
    WORK_WAIT_REPLY_REFUSED,
    WORK_WAIT_RESOLVED,
    WORK_WAIT_WITHDRAWN,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    FireWorkDeadline,
    RegisterWorkWait,
    ResolveWorkWait,
    StartWorkItem,
    UpdateWorkItem,
    WithdrawWorkWait,
    WorkState,
)
from perdura.kernel.context.work.publication_commands import version_facts
from perdura.kernel.context.work.publications import RESULT_VERSION_PUBLISHED
from perdura.kernel.context.work.reply_refusal import RecordInboundReplyRefusal
from perdura.kernel.context.work.results import publish_files
from perdura.kernel.context.work.wait_commands import (
    decide_fire_work_deadline,
    decide_record_inbound_reply_refusal,
    decide_register_work_wait,
    decide_resolve_work_wait,
    decide_withdraw_work_wait,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    FingerprintProjector,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.run.wait_message_view import ContextWaitMessageViews
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict

_VISIBLE_NAMES = frozenset(
    {
        WORK_CREATED,
        WORK_STARTED,
        WORK_COMPLETED,
        WORK_CANCELLED,
        WORK_WAIT_RESOLVED,
    }
)


type WorkDecisionFields = tuple[WorkState, ScheduleState, NativeOperationState]


class WorkStateSelector(Protocol):
    def __call__(self, state: BaseModel) -> WorkDecisionFields: ...


class WorkMessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


@dataclass(frozen=True)
class WorkCommandDependencies:
    state_selector: WorkStateSelector
    # A wait resolution re-checks each claimed pairing, and a `cel_condition`
    # is read over the Agent-visible message, which only this registry can
    # produce (WAIT-VIEW-001). It is the same registry Step admission's
    # planner matches through, so the two cannot disagree.
    message_definitions: EffectiveMessageDefinitionRegistry


class ResolveWorkWaitFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    work_item_id: WorkItemId
    registration_id: MessageId
    resolution_ids: tuple[MessageId, ...]
    registration_position: LogPosition
    resolution_positions: tuple[LogPosition, ...]
    message_id: MessageId
    occurred_at: OccurredAt
    deadline_cancel_message_id: MessageId | None


@dataclass(frozen=True)
class _ResolveFingerprintProjection:
    def __call__(self, data: BaseModel) -> BaseModel:
        command = require_closed_frozen_model_instance(
            data,
            model_type=ResolveWorkWait,
            location="work.definitions.resolve_fingerprint",
        )
        return ResolveWorkWaitFingerprint(
            work_item_id=command.work_item_id,
            registration_id=command.registration_id,
            resolution_ids=command.resolution_ids,
            registration_position=command.registration_position,
            resolution_positions=tuple(
                entry.resolution_position for entry in command.resolutions
            ),
            message_id=command.message_id,
            occurred_at=command.occurred_at,
            deadline_cancel_message_id=command.deadline_cancel_message_id,
        )


@dataclass(frozen=True)
class _Authorizer:
    state_selector: WorkStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        self.state_selector(state)
        context = require_closed_frozen_model_instance(
            state, model_type=ContextState, location="context.work.authorize"
        )
        if isinstance(data, CreateWorkItem):
            return data.context_id == context.record.context_id
        if isinstance(data, RegisterWorkWait):
            return any(
                run.invocation.run_id == data.run_id and run.phase is RunPhase.RUNNING
                for run in context.runs
            )
        return True


@dataclass(frozen=True)
class _Decision:
    input_model: type[BaseModel]
    dependencies: WorkCommandDependencies

    def __call__(
        self,
        data: BaseModel,
        state: BaseModel,
        resolved: BaseModel | None = None,
    ) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location=(
                f"work.definitions.decision model={self.input_model.__qualname__}"
            ),
        )
        del resolved
        work, schedules, operations = self.dependencies.state_selector(state)
        if isinstance(command, CreateWorkItem):
            return decide_create(command, work, schedules, operations=operations)
        if isinstance(command, StartWorkItem):
            return decide_start(command, work, schedules, operations=operations)
        if isinstance(command, UpdateWorkItem):
            return decide_update(command, work, schedules, operations=operations)
        if isinstance(command, CompleteWorkItem):
            context = require_closed_frozen_model_instance(
                state, model_type=ContextState, location="work.complete.publication"
            )
            publication, versions = (
                publish_files(
                    context,
                    command.files,
                    message_id=command.message_id,
                    occurred_at=command.occurred_at,
                    run_id=command.run_id,
                    title=command.title or work.require(command.work_item_id).goal,
                    work_item_id=command.work_item_id,
                )
                if command.files
                else (None, ())
            )
            completed = decide_complete(
                command, work, schedules, operations=operations, publication=publication
            )
            fired = work_item_event_fires(
                context.events,
                WorkItemEventValue(
                    work_item_id=command.work_item_id,
                    terminal_message_id=command.message_id,
                    phase=WorkItemEventPhase.COMPLETED,
                    attachments=tuple(
                        f"result:{ref.version_id}" for ref in publication.refs
                    )
                    if publication is not None
                    else (),
                    occurred_at=command.occurred_at,
                ),
                goal_revision=context.code_runs.goal_revision.value,
            )
            return (*version_facts(versions), *completed, *fired)
        if isinstance(command, CancelWorkItem):
            context = require_closed_frozen_model_instance(
                state, model_type=ContextState, location="work.cancel.events"
            )
            cancelled = decide_cancel(command, work, schedules, operations=operations)
            fired = work_item_event_fires(
                context.events,
                WorkItemEventValue(
                    work_item_id=command.work_item_id,
                    terminal_message_id=command.message_id,
                    phase=WorkItemEventPhase.CANCELLED,
                    occurred_at=command.occurred_at,
                ),
                goal_revision=context.code_runs.goal_revision.value,
            )
            return (*cancelled, *fired)
        if isinstance(command, RegisterWorkWait):
            return decide_register_work_wait(
                command, work, schedules, operations=operations
            )
        if isinstance(command, ResolveWorkWait):
            return decide_resolve_work_wait(
                command,
                work,
                schedules,
                operations=operations,
                views=ContextWaitMessageViews(
                    require_closed_frozen_model_instance(
                        state,
                        model_type=ContextState,
                        location="work.definitions.resolve_wait.current_state",
                    ),
                    self.dependencies.message_definitions,
                ),
            )
        if isinstance(command, WithdrawWorkWait):
            return decide_withdraw_work_wait(
                command, work, schedules, operations=operations
            )
        if isinstance(command, FireWorkDeadline):
            return decide_fire_work_deadline(
                command, work, schedules, operations=operations
            )
        if isinstance(command, RecordInboundReplyRefusal):
            return decide_record_inbound_reply_refusal(
                command, work, schedules, operations=operations
            )
        raise ValueError(
            "work.definitions.decision: unregistered command model; "
            f"model={type(command).__qualname__}"
        )


def work_message_definitions(
    reducer: WorkMessageReducer,
) -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=SchemaVersion(version),
            reducer=reducer,
        )
        for name, version, payload in WORK_MESSAGE_DEFINITION_HISTORY
    )


def work_command_definitions(
    dependencies: WorkCommandDependencies,
) -> tuple[CommandDefinition, ...]:
    specifications = (
        (CREATE_WORK, CreateWorkItem, (WORK_CREATED,)),
        (START_WORK, StartWorkItem, (WORK_STARTED,)),
        (UPDATE_WORK, UpdateWorkItem, (WORK_UPDATED,)),
        (
            COMPLETE_WORK,
            CompleteWorkItem,
            (RESULT_VERSION_PUBLISHED, WORK_COMPLETED, EVENT_FIRED),
        ),
        (
            CANCEL_WORK,
            CancelWorkItem,
            (WORK_CANCELLED, SCHEDULE_CANCELLED, CONTEXT_CHANGED, EVENT_FIRED),
        ),
        (
            REGISTER_WORK_WAIT,
            RegisterWorkWait,
            (
                WORK_WAIT_WITHDRAWN,
                SCHEDULE_CANCELLED,
                WORK_WAIT_REGISTERED,
                WORK_WAIT_RESOLVED,
                SCHEDULE_REGISTERED,
                CONTEXT_CHANGED,
            ),
        ),
        (
            RESOLVE_WORK_WAIT,
            ResolveWorkWait,
            (WORK_WAIT_RESOLVED, SCHEDULE_CANCELLED, CONTEXT_CHANGED),
        ),
        (
            WITHDRAW_WORK_WAIT,
            WithdrawWorkWait,
            (WORK_WAIT_WITHDRAWN, SCHEDULE_CANCELLED),
        ),
        (
            FIRE_WORK_DEADLINE,
            FireWorkDeadline,
            (
                SCHEDULE_FIRED,
                WORK_WAIT_RESOLVED,
                WORK_WAIT_DEADLINE_NOTICED,
                CONTEXT_CHANGED,
            ),
        ),
        (
            RECORD_REPLY_REFUSAL,
            RecordInboundReplyRefusal,
            (WORK_WAIT_REPLY_REFUSED,),
        ),
    )
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=input_model,
            fingerprint_projector=(
                FingerprintProjector(
                    projection_model=ResolveWorkWaitFingerprint,
                    covered_input_fields=tuple(input_model.model_fields),
                    project=_ResolveFingerprintProjection(),
                )
                if input_model is ResolveWorkWait
                else default_fingerprint_projector(input_model)
            ),
            authorizer=_Authorizer(dependencies.state_selector),
            decision=_Decision(input_model, dependencies),
            emitted_message_names=emitted,
        )
        for name, input_model, emitted in specifications
    )


__all__ = [
    "WorkCommandDependencies",
    "WorkMessageReducer",
    "WorkStateSelector",
    "work_command_definitions",
    "work_message_definitions",
]
