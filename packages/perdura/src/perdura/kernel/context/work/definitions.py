"""Work Message and Command definitions for the owning Job registry."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.plugin.events import WorkItemEventPhase, WorkItemEventValue
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.events.commands import work_item_event_fires
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.message_migrations import (
    CONTEXT_MESSAGE_MIGRATIONS,
    context_message_version,
)
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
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
    WORK_MESSAGE_PAYLOADS,
    WORK_STARTED,
    WORK_UPDATED,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkState,
)
from perdura.kernel.context.work.publication_commands import version_facts
from perdura.kernel.context.work.publications import RESULT_VERSION_PUBLISHED
from perdura.kernel.context.work.results import publish_files
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.operation.records import NativeOperationState
from pydantic import BaseModel

_VISIBLE_NAMES = frozenset(
    {
        WORK_CREATED,
        WORK_STARTED,
        WORK_COMPLETED,
        WORK_CANCELLED,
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
            schema_version=context_message_version(name),
            migration_chain=CONTEXT_MESSAGE_MIGRATIONS.get(name),
            reducer=reducer,
        )
        for name, payload in WORK_MESSAGE_PAYLOADS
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
            (WORK_CANCELLED, CONTEXT_CHANGED, EVENT_FIRED),
        ),
    )
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=input_model,
            fingerprint_projector=default_fingerprint_projector(input_model),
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
