"""A Context change reaches a Run as one line of one ``context.changed``."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_message_registry
from helpers.native_active_run import admit_active_run, native_active_run
from helpers.native_external_runs import NativeExternalRuns
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.change_transform import ContextChangedPresentation
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
)
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    CREATE_WORK,
    FIRE_WORK_DEADLINE,
    REGISTER_WORK_WAIT,
    START_WORK,
)
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    FireWorkDeadline,
    RegisterWorkWait,
    StartWorkItem,
    WorkCompleted,
    WorkCreated,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.wait import DeadlineWorkWait
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import MessageLogPage
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    ScheduleId,
    WorkItemId,
)

_WORK_ITEM_ID = WorkItemId("context-change-one-line")
_GOAL = "Draft the release note"
_RUNTIME_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:context-change-one-line"),
)


@dataclass(frozen=True)
class ContextWritePath:
    opened: NativeExternalRuns
    context_id: ContextId
    run_id: RunId
    bystander_context_id: ContextId
    bystander_run_id: RunId

    @property
    def state(self):
        return self.opened.contexts.resident_state(self.context_id)

    @property
    def bystander_state(self):
        return self.opened.contexts.resident_state(self.bystander_context_id)

    async def commit(self, command: Command) -> None:
        await self.opened.commands.submit(
            self.context_id, command, deadline=actor_test_deadline()
        )

    async def read_by_name(self, name):
        return await self.opened.contexts.read_by_name(
            self.context_id, name, after=LogPosition(0), limit=1000
        )


@asynccontextmanager
async def _two_contexts(store_root: Path):
    async with native_active_run(store_root) as (
        opened,
        context_id,
        run_id,
        _step_id,
    ):
        (
            bystander_context_id,
            bystander_run_id,
            _bystander_step_id,
        ) = await admit_active_run(opened, key="context-change-bystander")
        yield ContextWritePath(
            opened=opened,
            context_id=context_id,
            run_id=run_id,
            bystander_context_id=bystander_context_id,
            bystander_run_id=bystander_run_id,
        )


def _command(name, data, *, command_id: str) -> Command:
    return Command(command_id=CommandId(command_id), name=name, data=data)


def _delivery_ids(state, run_id: RunId) -> frozenset[MessageId]:
    return frozenset(
        delivery.message_id
        for delivery in state.inbox.deliveries
        if delivery.run_id == run_id
    )


def _wake_ids(state, run_id: RunId) -> frozenset[MessageId]:
    return frozenset(
        delivery.message_id
        for delivery in state.inbox.deliveries
        if delivery.run_id == run_id
        and context_input_wakes(
            state, delivery.message_id, context_message_registry(), run_id=run_id
        )
    )


def _create_work_item(context_id: ContextId) -> tuple[Command, MessageId]:
    command_id = "context-change-create-work"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            CREATE_WORK,
            CreateWorkItem(
                initial_refs=(),
                work_item_id=_WORK_ITEM_ID,
                context_id=context_id,
                goal=_GOAL,
                origin=WorkItemOrigin.RUNTIME,
                message_id=message_id,
                occurred_at=OccurredAt(20.0),
            ),
            command_id=command_id,
        ),
        message_id,
    )


def _start_work_item() -> tuple[Command, MessageId]:
    command_id = "context-change-start-work"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            START_WORK,
            StartWorkItem(
                work_item_id=_WORK_ITEM_ID,
                message_id=message_id,
                occurred_at=OccurredAt(21.0),
            ),
            command_id=command_id,
        ),
        message_id,
    )


def _complete_work_item() -> tuple[Command, MessageId]:
    command_id = "context-change-complete-work"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            COMPLETE_WORK,
            CompleteWorkItem(
                work_item_id=_WORK_ITEM_ID,
                message_id=message_id,
                occurred_at=OccurredAt(22.0),
            ),
            command_id=command_id,
        ),
        message_id,
    )


def _register_deadline_wait(run_id: RunId) -> tuple[Command, MessageId]:
    command_id = "context-change-register-wait"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            REGISTER_WORK_WAIT,
            RegisterWorkWait(
                run_id=run_id,
                work_item_id=_WORK_ITEM_ID,
                wait=DeadlineWorkWait(due_at=OccurredAt(30.0)),
                deadline_schedule_id=ScheduleId("context-change-wait"),
                message_id=message_id,
                occurred_at=OccurredAt(23.0),
                schedule_message_id=MessageId("context-change-wait-registered"),
            ),
            command_id=command_id,
        ),
        message_id,
    )


def _fire_deadline(registration_id: MessageId) -> tuple[Command, MessageId]:
    command_id = "context-change-fire-deadline"
    work_message_id = MessageId("context-change-wait-resolved")
    return (
        _command(
            FIRE_WORK_DEADLINE,
            FireWorkDeadline(
                work_item_id=_WORK_ITEM_ID,
                registration_id=registration_id,
                schedule_id=ScheduleId("context-change-wait"),
                schedule_message_id=MessageId("context-change-wait-fired"),
                work_message_id=work_message_id,
                fired_at=OccurredAt(30.0),
            ),
            command_id=command_id,
        ),
        work_message_id,
    )


def _delivered_context_changed(state, message_id: MessageId) -> ContextChanged:
    frame = state.inbox.frame(message_id)
    return ContextChanged.model_validate(frame.payload)


def _change_for_cause(committed: MessageLogPage, cause_id: MessageId) -> Message:
    (message,) = (
        message for _, _, message in committed if message.meta.caused_by == cause_id
    )
    return message


@pytest.mark.anyio
async def test_a_runtime_created_work_line_reaches_only_its_context_without_waking(
    tmp_path: Path,
) -> None:
    """A runtime Work line reaches its owning Context's Run, not another Context."""

    async with _two_contexts(tmp_path) as path:
        actor_before = _delivery_ids(path.state, path.run_id)
        bystander_before = _delivery_ids(path.bystander_state, path.bystander_run_id)
        actor_wake_before = _wake_ids(path.state, path.run_id)
        bystander_wake_before = _wake_ids(path.bystander_state, path.bystander_run_id)

        create, created_id = _create_work_item(path.context_id)
        await path.commit(create)
        committed = await path.read_by_name(CONTEXT_CHANGED)
        change_id = _change_for_cause(committed, created_id).meta.id

        actor_after = _delivery_ids(path.state, path.run_id)
        bystander_after = _delivery_ids(path.bystander_state, path.bystander_run_id)
        actor_wake_after = _wake_ids(path.state, path.run_id)
        bystander_wake_after = _wake_ids(path.bystander_state, path.bystander_run_id)
        payload = _delivered_context_changed(path.state, change_id)

    assert actor_after == actor_before | {change_id}
    assert bystander_after == bystander_before
    assert actor_wake_after == actor_wake_before
    assert bystander_wake_after == bystander_wake_before
    assert len(payload.lines) == 1
    assert isinstance(payload.lines[0], WorkChangeLine)
    assert payload.lines[0].transition is WorkChangeTransition.CREATED
    assert payload.lines[0].owner_context_id == path.context_id


@pytest.mark.anyio
@pytest.mark.parametrize("transition", ["start", "complete"])
async def test_an_owner_caused_work_line_is_committed_but_reaches_no_run(
    tmp_path: Path,
    transition: str,
) -> None:
    """An owner Work call is acknowledged by its tool result, not its own line."""

    async with _two_contexts(tmp_path) as path:
        create, _created_id = _create_work_item(path.context_id)
        await path.commit(create)
        if transition == "complete":
            prior_start, _prior_started_id = _start_work_item()
            await path.commit(prior_start)

        actor_before = _delivery_ids(path.state, path.run_id)
        bystander_before = _delivery_ids(path.bystander_state, path.bystander_run_id)
        actor_wake_before = _wake_ids(path.state, path.run_id)
        bystander_wake_before = _wake_ids(path.bystander_state, path.bystander_run_id)

        command, command_message_id = (
            _start_work_item() if transition == "start" else _complete_work_item()
        )
        await path.commit(command)

        actor_after = _delivery_ids(path.state, path.run_id)
        bystander_after = _delivery_ids(path.bystander_state, path.bystander_run_id)
        actor_wake_after = _wake_ids(path.state, path.run_id)
        bystander_wake_after = _wake_ids(path.bystander_state, path.bystander_run_id)
        committed = await path.read_by_name(CONTEXT_CHANGED)
        change = _change_for_cause(committed, command_message_id)
        payload = ContextChanged.model_validate(change.data)

    assert actor_after == actor_before
    assert bystander_after == bystander_before
    assert actor_wake_after == actor_wake_before
    assert bystander_wake_after == bystander_wake_before
    assert len(payload.lines) == 1
    line = payload.lines[0]
    assert isinstance(line, WorkChangeLine)
    assert line.cause is WorkChangeCause.OWNER_CALL
    assert line.goal == _GOAL


@pytest.mark.anyio
async def test_canonical_work_facts_reach_no_run_without_their_change_line(
    tmp_path: Path,
) -> None:
    """Canonical Work facts stay in the log; only addressed change lines reach Runs."""

    async with _two_contexts(tmp_path) as path:
        create, created_id = _create_work_item(path.context_id)
        await path.commit(create)
        start, started_id = _start_work_item()
        await path.commit(start)
        complete, completed_id = _complete_work_item()
        await path.commit(complete)

        actor_inbox = _delivery_ids(path.state, path.run_id)
        bystander_inbox = _delivery_ids(path.bystander_state, path.bystander_run_id)
        canonical_ids = frozenset({created_id, started_id, completed_id})
        committed = await path.read_by_name(CONTEXT_CHANGED)
        created_change_id = _change_for_cause(committed, created_id).meta.id
        owner_caused_change_ids = {
            _change_for_cause(committed, cause_id).meta.id
            for cause_id in (started_id, completed_id)
        }
        canonical_facts = {
            name: await path.read_by_name(name)
            for name in (WORK_CREATED, WORK_STARTED, WORK_COMPLETED)
        }
        definitions = context_message_registry()

    assert all(len(messages) == 1 for messages in canonical_facts.values())
    assert all(
        definitions.has_presentation(name) is False
        for name in (
            WORK_CREATED,
            WORK_STARTED,
            WORK_COMPLETED,
            WORK_WAIT_RESOLVED,
        )
    )
    assert created_change_id in actor_inbox
    assert not ((owner_caused_change_ids | {created_change_id}) & bystander_inbox)
    assert not (owner_caused_change_ids & actor_inbox)
    assert canonical_ids & (actor_inbox | bystander_inbox) == frozenset()


@pytest.mark.anyio
async def test_a_wait_outcome_line_names_the_wait_the_fact_was_about(
    tmp_path: Path,
) -> None:
    """A resolved Context wait exposes its exact target only to runtime delivery."""

    async with _two_contexts(tmp_path) as path:
        create, _created_id = _create_work_item(path.context_id)
        await path.commit(create)
        start, started_id = _start_work_item()
        await path.commit(start)
        register, registration_id = _register_deadline_wait(path.run_id)
        await path.commit(register)
        fire, _ = _fire_deadline(registration_id)
        await path.commit(fire)

        committed = await path.read_by_name(CONTEXT_CHANGED)
        started_change = ContextChanged.model_validate(
            _change_for_cause(committed, started_id).data
        )
        resolutions = [
            message
            for _, _, message in committed
            if any(
                line.transition is WorkChangeTransition.WAIT_RESOLVED
                for line in ContextChanged.model_validate(message.data).lines
                if isinstance(line, WorkChangeLine)
            )
        ]
        owner_state = path.state
        delivered_ids = _delivery_ids(owner_state, path.run_id)

    assert len(resolutions) == 1, [message.meta.id for message in resolutions]
    resolution_message = resolutions[0]
    resolution_change = ContextChanged.model_validate(resolution_message.data)
    assert resolution_message.meta.id in delivered_ids
    (resolution_line,) = resolution_change.lines
    assert isinstance(resolution_line, WorkChangeLine)
    assert resolution_line.transition is WorkChangeTransition.WAIT_RESOLVED
    assert (resolution_line.work_item_id, resolution_line.registration_id) == (
        _WORK_ITEM_ID,
        registration_id,
    )
    assert any(
        delivery.message_id == resolution_message.meta.id
        and context_input_wakes(
            owner_state,
            delivery.message_id,
            context_message_registry(),
            run_id=delivery.run_id,
        )
        for delivery in owner_state.inbox.deliveries
        if delivery.run_id == path.run_id
    )

    (started_line,) = started_change.lines
    assert isinstance(started_line, WorkChangeLine)
    assert (started_line.work_item_id, started_line.registration_id) == (None, None)

    names_no_wait = resolution_message.model_copy(
        update={
            "data": ContextChanged(
                lines=(
                    resolution_line.model_copy(
                        update={"work_item_id": None, "registration_id": None}
                    ),
                )
            )
        }
    )
    presentation = ContextChangedPresentation()
    assert (
        presentation(resolution_message, AgentViewContext()).data
        == presentation(names_no_wait, AgentViewContext()).data
    )


@pytest.mark.anyio
async def test_the_dashboard_milestone_reads_still_yield_the_canonical_facts(
    tmp_path: Path,
) -> None:
    """Canonical Context Work reads retain the facts behind Work milestones."""

    async with _two_contexts(tmp_path) as path:
        create, created_id = _create_work_item(path.context_id)
        await path.commit(create)
        start, started_id = _start_work_item()
        await path.commit(start)
        complete, completed_id = _complete_work_item()
        await path.commit(complete)

        read_created = await path.read_by_name(WORK_CREATED)
        read_started = await path.read_by_name(WORK_STARTED)
        read_completed = await path.read_by_name(WORK_COMPLETED)
        item = path.state.work.require(_WORK_ITEM_ID)

    assert tuple(message.meta.id for _, _, message in read_created) == (created_id,)
    assert tuple(message.meta.id for _, _, message in read_started) == (started_id,)
    assert tuple(message.meta.id for _, _, message in read_completed) == (completed_id,)
    assert WorkCreated.model_validate(read_created[0][2].data).work_item.goal == _GOAL
    assert (
        WorkCompleted.model_validate(read_completed[0][2].data).work_item_id
        == _WORK_ITEM_ID
    )
    assert item.phase is WorkPhase.COMPLETED
    assert item.goal == _GOAL


@pytest.mark.anyio
async def test_a_title_change_is_recorded_without_agent_delivery_or_waking(
    tmp_path: Path,
) -> None:
    """A title edit preserves the goal and records no Agent input or wake."""

    async with _two_contexts(tmp_path) as path:
        actor_before = _delivery_ids(path.state, path.run_id)
        bystander_before = _delivery_ids(path.bystander_state, path.bystander_run_id)
        actor_wake_before = _wake_ids(path.state, path.run_id)
        bystander_wake_before = _wake_ids(path.bystander_state, path.bystander_run_id)
        current = path.state.record
        command_id = "context-change-metadata"
        message_id = derive_message_id(CommandId(command_id), 0)
        await path.commit(
            _command(
                CHANGE_CONTEXT_METADATA,
                ChangeContextMetadata(
                    context_id=path.context_id,
                    expected_revision=current.revision,
                    title="Renamed Context",
                    message_id=message_id,
                    occurred_at=OccurredAt(60.0),
                    source=_RUNTIME_SOURCE,
                ),
                command_id=command_id,
            )
        )

        actor_wake_after = _wake_ids(path.state, path.run_id)
        bystander_wake_after = _wake_ids(path.bystander_state, path.bystander_run_id)
        state = path.state
        actor_after = _delivery_ids(state, path.run_id)
        bystander_after = _delivery_ids(path.bystander_state, path.bystander_run_id)
        canonical_metadata = await path.read_by_name(CONTEXT_METADATA_CHANGED)
        definitions = context_message_registry()

    assert actor_wake_after == actor_wake_before
    assert bystander_wake_after == bystander_wake_before
    assert actor_after == actor_before
    assert bystander_after == bystander_before
    assert tuple(message.meta.id for _, _, message in canonical_metadata) == (
        message_id,
    )
    assert definitions.has_presentation(CONTEXT_METADATA_CHANGED) is True
    assert state.record.title == "Renamed Context"
    assert state.record.goal == current.goal
    assert state.record.goal_signature == current.goal_signature
    assert state.record.revision == current.revision + 1


pytestmark = pytest.mark.contract_family("runtime.context")
