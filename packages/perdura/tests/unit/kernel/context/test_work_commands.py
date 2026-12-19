"""WorkItems remain Context commitments across independent Run settlement."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_commands
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.actor import ContextActor
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import CREATE_WORK, UPDATE_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.kernel.messaging.definition_installation import (
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import BaseModel, ValidationError


def _apply(state: ContextState, name: str, data: BaseModel) -> ContextState:
    command = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == name
    )
    for message in command.decision(data, state):
        definition = next(
            item
            for item in context_message_definitions()
            if item.name == message.meta.name
        )
        resulting = definition.reducer(state, message)
        if not isinstance(resulting, ContextState):
            raise TypeError("Context command must preserve its aggregate")
        state = resulting
    return state


def test_context_work_completion_does_not_settle_run_or_submit_result() -> None:
    context_id = ContextId("work")
    initial = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Work",
            instructions="Durable goal",
        ),
    )
    created = _apply(
        initial,
        "work.create",
        CreateWorkItem(
            work_item_id=WorkItemId("plan"),
            context_id=context_id,
            goal="Investigate",
            done_when=("Evidence is recorded",),
            initial_refs=(MessageId("instruction"),),
            origin=WorkItemOrigin.AGENT,
            message_id=MessageId("created"),
            occurred_at=OccurredAt(1),
        ),
    )
    started = _apply(
        created,
        "work.start",
        StartWorkItem(
            work_item_id=WorkItemId("plan"),
            message_id=MessageId("started"),
            occurred_at=OccurredAt(2),
        ),
    )
    completed = _apply(
        started,
        "work.complete",
        CompleteWorkItem(
            work_item_id=WorkItemId("plan"),
            message_id=MessageId("completed"),
            occurred_at=OccurredAt(3),
        ),
    )
    item = completed.work.require(WorkItemId("plan"))
    assert item.context_id == context_id
    assert item.phase is WorkPhase.COMPLETED
    assert item.refs[0].message_id == MessageId("instruction")
    assert completed.runs == initial.runs
    assert tuple(
        head for item in completed.work.items for head in item.results
    ) == tuple(head for item in initial.work.items for head in item.results)
    assert completed.record == initial.record


def test_work_creation_requires_explicit_references() -> None:
    with pytest.raises(ValidationError) as error:
        CreateWorkItem.model_validate(
            {
                "work_item_id": "work-1",
                "context_id": "context-1",
                "goal": "Ship it",
                "origin": "agent",
                "message_id": "instruction",
                "occurred_at": 1,
            }
        )
    assert [row["loc"] for row in error.value.errors()] == [("initial_refs",)]


class _NoDefinitionPublications:
    async def load(
        self, message: Message, state: BaseModel
    ) -> ValidatedMessageDefinitionPublication:
        raise AssertionError(message.meta.name)


@pytest.mark.anyio
async def test_work_update_keeps_unrelated_partitions_and_refuses_foreign_provenance(
    tmp_path: Path,
) -> None:
    context_id = ContextId("work")
    work_item_id = WorkItemId("investigate")
    initial = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Investigate",
        )
    )
    bootstrap = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        bootstrap.register(definition)
    bootstrap.close()
    definitions, installer = compose_effective_message_definition_registry(bootstrap)
    commands = CommandDefinitionRegistry()
    for command in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    ):
        commands.register(command)
    commands.close()
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "work.db",
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(context_id)),
        initial_plan=plan_initial_context_state(initial),
    )
    faults: list[BaseException] = []
    actor = ContextActor(
        message_log=log,
        initial_state=initial,
        commands=commands,
        message_definitions=definitions,
        publication_loader=_NoDefinitionPublications(),
        publication_installer=installer,
        observer=LogAdvanceHub(location="Work command test"),
        on_fault=faults.append,
        mailbox_capacity=8,
        shutdown_timeout_seconds=5,
    )
    async with actor.running():
        with pytest.raises(CommandDecisionRefused) as refusal:
            await actor.ref.ask(
                Command(
                    command_id=CommandId("foreign"),
                    name=CREATE_WORK,
                    data=CreateWorkItem(
                        work_item_id=WorkItemId("foreign"),
                        context_id=context_id,
                        goal="Investigate",
                        initial_refs=(MessageId("instruction"),),
                        origin=WorkItemOrigin.AGENT,
                        message_id=MessageId("foreign"),
                        occurred_at=OccurredAt(1),
                        run_id=RunId("foreign"),
                        step_id=StepId("foreign"),
                    ),
                ),
                deadline=actor_test_deadline(),
            )
        assert isinstance(refusal.value.__cause__, ValidationError)
        assert await log.high_water() == initial.log_position
        await actor.ref.ask(
            Command(
                command_id=CommandId("create"),
                name=CREATE_WORK,
                data=CreateWorkItem(
                    work_item_id=work_item_id,
                    context_id=context_id,
                    goal="Investigate",
                    initial_refs=(MessageId("instruction"),),
                    origin=WorkItemOrigin.AGENT,
                    message_id=MessageId("created"),
                    occurred_at=OccurredAt(2),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        before = actor.state
        receipt = await actor.ref.ask(
            Command(
                command_id=CommandId("update"),
                name=UPDATE_WORK,
                data=UpdateWorkItem(
                    work_item_id=work_item_id,
                    goal="Summarize the evidence",
                    message_id=MessageId("updated"),
                    occurred_at=OccurredAt(3),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        after = actor.state
        assert receipt.message_ids == (MessageId("updated"),)
        assert after.work.require(work_item_id).goal == "Summarize the evidence"
        for field in ContextState.model_fields.keys() - {"log_position", "work"}:
            assert getattr(after, field) is getattr(before, field), field
    assert not faults
