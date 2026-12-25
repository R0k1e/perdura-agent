"""A Context change is one line of one ``context.changed``, read from state."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.active_inference import admit_active_inference
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_message_registry
from helpers.context_view import ContextView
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
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    CONTEXT_METADATA_CHANGED,
    ChangeContextMetadata,
)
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
    inference: InferenceAdmission
    bystander_context_id: ContextId
    bystander_inference: InferenceAdmission

    @property
    def state(self) -> ContextView:
        return self.opened.contexts.read_at_once(self.context_id, ContextView.of)

    @property
    def bystander_state(self) -> ContextView:
        return self.opened.contexts.read_at_once(
            self.bystander_context_id, ContextView.of
        )

    async def commit(self, command: Command) -> None:
        await self.opened.commands.submit(
            self.context_id, command, deadline=actor_test_deadline()
        )

    async def model_state(self, *, bystander: bool = False) -> str:
        """The volatile Context segment the active Inference's prompt reads."""

        context_id = self.bystander_context_id if bystander else self.context_id
        admission = self.bystander_inference if bystander else self.inference
        execution = await self.opened.configurations.inference_execution(
            context_id, admission.origin.operation_id
        )
        prompt = await self.opened.contexts.read(
            context_id,
            lambda rows: (
                render_inference_prompt(rows, execution, admission.origin).snapshot
            ),
        )
        assert prompt.context_segments is not None
        return prompt.context_segments.volatile

    async def read_by_name(self, name):
        return await self.opened.contexts.read_by_name(
            self.context_id, name, after=LogPosition(0), limit=1000
        )


@asynccontextmanager
async def _two_contexts(store_root: Path):
    async with native_external_runs(store_root) as opened:
        context_id, inference = await admit_active_inference(opened)
        bystander_context_id, bystander_inference = await admit_active_inference(
            opened, key="context-change-bystander"
        )
        yield ContextWritePath(
            opened=opened,
            context_id=context_id,
            inference=inference,
            bystander_context_id=bystander_context_id,
            bystander_inference=bystander_inference,
        )


def _command(name, data, *, command_id: str) -> Command:
    return Command(command_id=CommandId(command_id), name=name, data=data)


def _delivery_ids(state: ContextView) -> frozenset[MessageId]:
    """The inputs a native Context holds for its own Inference."""

    return frozenset(item.message_id for item in state.inputs)


def _wake_ids(state: ContextView) -> frozenset[MessageId]:
    return frozenset(
        item.message_id for item in state.inputs if state.wakes(item.message_id)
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


@pytest.mark.anyio
async def test_inference_reads_only_its_own_current_work_items(tmp_path: Path) -> None:
    async with _two_contexts(tmp_path) as path:
        actor_before = _wake_ids(path.state)
        bystander_before = _wake_ids(path.bystander_state)
        create, created_id = _create_work_item(path.context_id)
        await path.commit(create)

        assert (await path.model_state()).count(_GOAL) == 1
        assert _GOAL not in await path.model_state(bystander=True)
        assert _wake_ids(path.state) == actor_before
        assert _wake_ids(path.bystander_state) == bystander_before
        complete, completed_id = _complete_work_item()
        await path.commit(complete)
        assert _GOAL not in await path.model_state()
        assert _GOAL not in await path.model_state(bystander=True)
        reopen, reopened_id = _start_work_item()
        await path.commit(reopen)
        assert (await path.model_state()).count(_GOAL) == 1
        assert _GOAL not in await path.model_state(bystander=True)

        canonical = await path.read_by_name(CONTEXT_CHANGED)
        for cause in (created_id, completed_id, reopened_id):
            change = _change_for_cause(canonical, cause)
            assert len(ContextChanged.model_validate(change.data).lines) == 1


def _change_for_cause(committed: MessageLogPage, cause_id: MessageId) -> Message:
    (message,) = (
        message for _, _, message in committed if message.meta.caused_by == cause_id
    )
    return message


@pytest.mark.anyio
async def test_a_runtime_created_work_line_reaches_only_its_context_without_waking(
    tmp_path: Path,
) -> None:
    """A native Inference reads current Work from state; no change line is input."""

    async with _two_contexts(tmp_path) as path:
        actor_before = _delivery_ids(path.state)
        bystander_before = _delivery_ids(path.bystander_state)
        actor_wake_before = _wake_ids(path.state)
        bystander_wake_before = _wake_ids(path.bystander_state)

        create, created_id = _create_work_item(path.context_id)
        await path.commit(create)
        committed = await path.read_by_name(CONTEXT_CHANGED)
        change = _change_for_cause(committed, created_id)

        actor_after = _delivery_ids(path.state)
        bystander_after = _delivery_ids(path.bystander_state)
        actor_wake_after = _wake_ids(path.state)
        bystander_wake_after = _wake_ids(path.bystander_state)
        payload = ContextChanged.model_validate(change.data)

    assert actor_after == actor_before
    assert bystander_after == bystander_before
    assert actor_wake_after == actor_wake_before
    assert bystander_wake_after == bystander_wake_before
    assert len(payload.lines) == 1
    assert isinstance(payload.lines[0], WorkChangeLine)
    assert payload.lines[0].transition is WorkChangeTransition.CREATED
    assert payload.lines[0].owner_context_id == path.context_id


@pytest.mark.anyio
@pytest.mark.parametrize("transition", ["reopen", "complete"])
async def test_an_owner_caused_work_line_is_committed_but_reaches_no_run(
    tmp_path: Path,
    transition: str,
) -> None:
    """An owner Work call is acknowledged by its tool result, not its own line."""

    async with _two_contexts(tmp_path) as path:
        create, _created_id = _create_work_item(path.context_id)
        await path.commit(create)
        if transition == "reopen":
            prior_complete, _prior_completed_id = _complete_work_item()
            await path.commit(prior_complete)

        actor_before = _delivery_ids(path.state)
        bystander_before = _delivery_ids(path.bystander_state)
        actor_wake_before = _wake_ids(path.state)
        bystander_wake_before = _wake_ids(path.bystander_state)

        command, command_message_id = (
            _start_work_item() if transition == "reopen" else _complete_work_item()
        )
        await path.commit(command)

        actor_after = _delivery_ids(path.state)
        bystander_after = _delivery_ids(path.bystander_state)
        actor_wake_after = _wake_ids(path.state)
        bystander_wake_after = _wake_ids(path.bystander_state)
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
    """Canonical Work facts and their change lines stay in the log, not in input."""

    async with _two_contexts(tmp_path) as path:
        create, created_id = _create_work_item(path.context_id)
        await path.commit(create)
        complete, completed_id = _complete_work_item()
        await path.commit(complete)
        # A WorkItem is active once created; a start fact is now a reopen.
        start, started_id = _start_work_item()
        await path.commit(start)

        actor_inbox = _delivery_ids(path.state)
        bystander_inbox = _delivery_ids(path.bystander_state)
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
        definitions.has_visibility(name) is False
        for name in (
            WORK_CREATED,
            WORK_STARTED,
            WORK_COMPLETED,
        )
    )
    assert created_change_id not in actor_inbox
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
        complete, completed_id = _complete_work_item()
        await path.commit(complete)
        # A WorkItem is active once created; a start fact is now a reopen.
        start, started_id = _start_work_item()
        await path.commit(start)

        read_created = await path.read_by_name(WORK_CREATED)
        read_started = await path.read_by_name(WORK_STARTED)
        read_completed = await path.read_by_name(WORK_COMPLETED)
        item = path.state.work_item(_WORK_ITEM_ID)

    assert tuple(message.meta.id for _, _, message in read_created) == (created_id,)
    assert tuple(message.meta.id for _, _, message in read_started) == (started_id,)
    assert tuple(message.meta.id for _, _, message in read_completed) == (completed_id,)
    assert WorkCreated.model_validate(read_created[0][2].data).work_item.goal == _GOAL
    assert (
        WorkCompleted.model_validate(read_completed[0][2].data).work_item_id
        == _WORK_ITEM_ID
    )
    assert item.phase is WorkPhase.ACTIVE
    assert item.goal == _GOAL


@pytest.mark.anyio
async def test_a_title_change_is_recorded_without_agent_delivery_or_waking(
    tmp_path: Path,
) -> None:
    """A title edit preserves the goal and records no Agent input or wake."""

    async with _two_contexts(tmp_path) as path:
        actor_before = _delivery_ids(path.state)
        bystander_before = _delivery_ids(path.bystander_state)
        actor_wake_before = _wake_ids(path.state)
        bystander_wake_before = _wake_ids(path.bystander_state)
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

        actor_wake_after = _wake_ids(path.state)
        bystander_wake_after = _wake_ids(path.bystander_state)
        state = path.state
        actor_after = _delivery_ids(state)
        bystander_after = _delivery_ids(path.bystander_state)
        canonical_metadata = await path.read_by_name(CONTEXT_METADATA_CHANGED)
        definitions = context_message_registry()

    assert actor_wake_after == actor_wake_before
    assert bystander_wake_after == bystander_wake_before
    assert actor_after == actor_before
    assert bystander_after == bystander_before
    assert tuple(message.meta.id for _, _, message in canonical_metadata) == (
        message_id,
    )
    assert definitions.has_visibility(CONTEXT_METADATA_CHANGED) is True
    assert state.record.title == "Renamed Context"
    assert state.record.instructions == current.instructions
    assert state.record.revision == current.revision + 1


pytestmark = pytest.mark.contract_family("runtime.context")
