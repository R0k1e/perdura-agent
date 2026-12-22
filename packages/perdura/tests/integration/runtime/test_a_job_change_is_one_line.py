"""A Context change reaches a Run as one line of one ``context.changed``."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.active_inference import admit_active_inference
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_message_registry
from helpers.native_active_run import admit_active_run
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.commands import (
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
)
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
)
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    WorkCompleted,
    WorkCreated,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.execution.inference_prompt import render_inference_prompt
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
async def _two_contexts(store_root: Path, *, native: bool = False):
    async with native_external_runs(store_root) as opened:
        if native:
            context_id, run_id = await admit_active_inference(opened)
            bystander_context_id, bystander_run_id = await admit_active_inference(
                opened, key="context-change-bystander"
            )
        else:
            context_id, run_id, _ = await admit_active_run(opened)
            bystander_context_id, bystander_run_id, _ = await admit_active_run(
                opened, key="context-change-bystander"
            )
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


def _delivered_context_changed(state, message_id: MessageId) -> ContextChanged:
    frame = state.inbox.frame(message_id)
    return ContextChanged.model_validate(frame.payload)


def _model_state(state: ContextState, run_id: RunId) -> str:
    run = state.run(run_id)
    input_message_id = run.invocation.input_message_id
    assert input_message_id is not None
    prompt = render_inference_prompt(
        state,
        run,
        ContextInferenceOrigin(
            run_id=run_id,
            operation_id=run.invocation.operation_id,
            input_message_id=input_message_id,
        ),
    ).snapshot
    assert prompt.context_segments is not None
    return prompt.context_segments.volatile


@pytest.mark.anyio
async def test_inference_reads_only_its_own_current_work_items(tmp_path: Path) -> None:
    async with _two_contexts(tmp_path, native=True) as path:
        actor_before = _wake_ids(path.state, path.run_id)
        bystander_before = _wake_ids(path.bystander_state, path.bystander_run_id)
        create, created_id = _create_work_item(path.context_id)
        await path.commit(create)

        assert _model_state(path.state, path.run_id).count(_GOAL) == 1
        assert _GOAL not in _model_state(path.bystander_state, path.bystander_run_id)
        assert _wake_ids(path.state, path.run_id) == actor_before
        assert (
            _wake_ids(path.bystander_state, path.bystander_run_id) == bystander_before
        )
        start, started_id = _start_work_item()
        await path.commit(start)
        assert _model_state(path.state, path.run_id).count(_GOAL) == 1
        assert _GOAL not in _model_state(path.bystander_state, path.bystander_run_id)
        complete, completed_id = _complete_work_item()
        await path.commit(complete)
        assert _GOAL not in _model_state(path.state, path.run_id)
        assert _GOAL not in _model_state(path.bystander_state, path.bystander_run_id)

        canonical = await path.read_by_name(CONTEXT_CHANGED)
        for cause in (created_id, started_id, completed_id):
            change = _change_for_cause(canonical, cause)
            assert len(ContextChanged.model_validate(change.data).lines) == 1
        assert not path.state.steps
        assert not path.bystander_state.steps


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
        )
    )
    assert created_change_id in actor_inbox
    assert not ((owner_caused_change_ids | {created_change_id}) & bystander_inbox)
    assert not (owner_caused_change_ids & actor_inbox)
    assert canonical_ids & (actor_inbox | bystander_inbox) == frozenset()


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
    assert state.record.instructions == current.instructions
    assert state.record.revision == current.revision + 1


pytestmark = pytest.mark.contract_family("runtime.context")
