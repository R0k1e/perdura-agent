"""A Context Message reaches the Run its native declaration addresses."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_definitions import context_message_registry
from helpers.native_active_run import (
    admit_active_run,
    create_native_context,
    native_active_run,
)
from helpers.native_external_runs import native_external_runs
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    FixedLane,
    OwnRunAudience,
    WakeNever,
    WakeWhen,
)
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.commands import (
    CREATE_WORK,
    REGISTER_WORK_WAIT,
    START_WORK,
    WITHDRAW_WORK_WAIT,
)
from perdura.kernel.context.work.messages import (
    WORK_CREATED,
    WORK_WAIT_REGISTERED,
    WORK_WAIT_RESOLVED,
    WORK_WAIT_WITHDRAWN,
)
from perdura.kernel.context.work.models import (
    CreateWorkItem,
    RegisterWorkWait,
    StartWorkItem,
    WithdrawWorkWait,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.wait import MessageMatch, MessageWorkWait
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    opening_brief_message_ids,
)
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.commands import StartRun
from perdura.kernel.run.definitions import START_RUN
from perdura.kernel.run.inbox_lane import classify_inbox_lane
from perdura.kernel.run.messages import RUN_STARTED
from perdura.kernel.run.special_requests import (
    REQUEST_RUN_COMPRESSION,
    RUN_COMPRESSION_REQUESTED,
    RequestRunCompression,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    StepSeq,
    WorkItemId,
)

_WORK_ITEM_ID = WorkItemId("context-message-audience")
_RUNTIME_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:context-message-audience"),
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


def _delivered_message_names(state, run_id: RunId) -> frozenset:
    owned = _delivery_ids(state, run_id)
    return frozenset(
        frame.meta.name for frame in state.inbox.frames if frame.message_id in owned
    )


def _create_work_item(context_id: ContextId) -> tuple[Command, MessageId]:
    command_id = "context-audience-create-work"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            CREATE_WORK,
            CreateWorkItem(
                initial_refs=(),
                work_item_id=_WORK_ITEM_ID,
                context_id=context_id,
                goal="Prove the Context broadcast audience",
                origin=WorkItemOrigin.RUNTIME,
                message_id=message_id,
                occurred_at=OccurredAt(20.0),
            ),
            command_id=command_id,
        ),
        message_id,
    )


def _start_work_item() -> Command:
    command_id = "context-audience-start-work"
    return _command(
        START_WORK,
        StartWorkItem(
            work_item_id=_WORK_ITEM_ID,
            message_id=derive_message_id(CommandId(command_id), 0),
            occurred_at=OccurredAt(35.0),
        ),
        command_id=command_id,
    )


def _register_wait(run_id: RunId) -> tuple[Command, MessageId]:
    command_id = "context-audience-register-wait"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            REGISTER_WORK_WAIT,
            RegisterWorkWait(
                run_id=run_id,
                work_item_id=_WORK_ITEM_ID,
                wait=MessageWorkWait(
                    matches=(MessageMatch(reply_to=MessageId("nothing-answers-this")),)
                ),
                message_id=message_id,
                occurred_at=OccurredAt(40.0),
            ),
            command_id=command_id,
        ),
        message_id,
    )


def _withdraw_wait(registration_id: MessageId) -> tuple[Command, MessageId]:
    command_id = "context-audience-withdraw-wait"
    message_id = derive_message_id(CommandId(command_id), 0)
    return (
        _command(
            WITHDRAW_WORK_WAIT,
            WithdrawWorkWait(
                work_item_id=_WORK_ITEM_ID,
                registration_id=registration_id,
                message_id=message_id,
                occurred_at=OccurredAt(41.0),
            ),
            command_id=command_id,
        ),
        message_id,
    )


async def _context_between_steps(opened):
    context_id = await create_native_context(
        opened, key="context-audience-compression-run"
    )
    await opened.conversation.dispatch_pending_context_conversation(context_id)
    (execution,) = (await opened.contexts.snapshot(context_id)).runs
    run_id = execution.invocation.run_id
    command_id = CommandId("context-audience-start-run")
    await opened.commands.submit(
        context_id,
        Command(
            command_id=command_id,
            name=START_RUN,
            data=StartRun(
                context_id=context_id,
                run_id=run_id,
                message_id=MessageId("context-audience-run-started"),
                occurred_at=OccurredAt(4.0),
                source=_RUNTIME_SOURCE,
                opening_facts=RunOpeningFacts(),
                opening_brief_message_ids=opening_brief_message_ids(command_id),
            ),
        ),
        deadline=actor_test_deadline(),
    )
    return context_id, run_id


async def _request_compression(opened, context_id: ContextId, run_id: RunId):
    command_id = "context-audience-request-compression"
    message_id = derive_message_id(CommandId(command_id), 0)
    await opened.commands.submit(
        context_id,
        _command(
            REQUEST_RUN_COMPRESSION,
            RequestRunCompression(
                context_id=context_id,
                run_id=run_id,
                plan=CodeHistoryCompactionPlan(
                    mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
                    source_characters=0,
                    source_step_range=CodeHistorySourceRange(
                        start_step_index=StepSeq(0),
                        end_step_index=StepSeq(0),
                    ),
                    keep_steps=1,
                ),
                message_id=message_id,
                occurred_at=OccurredAt(30.0),
                source=_RUNTIME_SOURCE,
            ),
            command_id=command_id,
        ),
        deadline=actor_test_deadline(),
    )
    return message_id


async def _read_by_name(opened, context_id: ContextId, name):
    return await opened.contexts.read_by_name(
        context_id, name, after=LogPosition(0), limit=1000
    )


@pytest.mark.anyio
async def test_a_context_broadcast_fact_reaches_only_its_context_without_waking(
    tmp_path: Path,
) -> None:
    """A Work change targets its owning Context and is not itself a wake."""

    async with native_active_run(tmp_path) as (opened, context_id, run_id, _step_id):
        bystander_context_id, bystander_run_id, _ = await admit_active_run(
            opened, key="context-audience-bystander"
        )
        actor_before = _delivery_ids(opened.contexts.resident_state(context_id), run_id)
        bystander_before = _delivery_ids(
            opened.contexts.resident_state(bystander_context_id), bystander_run_id
        )
        actor_wake_before = _wake_ids(
            opened.contexts.resident_state(context_id), run_id
        )
        bystander_wake_before = _wake_ids(
            opened.contexts.resident_state(bystander_context_id), bystander_run_id
        )

        create, work_created_id = _create_work_item(context_id)
        await opened.commands.submit(context_id, create, deadline=actor_test_deadline())
        changes = await _read_by_name(opened, context_id, CONTEXT_CHANGED)
        (change_id,) = (
            message.meta.id
            for _, _, message in changes
            if message.meta.caused_by == work_created_id
        )

        actor_state = opened.contexts.resident_state(context_id)
        bystander_state = opened.contexts.resident_state(bystander_context_id)
        actor_after = _delivery_ids(actor_state, run_id)
        bystander_after = _delivery_ids(bystander_state, bystander_run_id)
        actor_wake_after = _wake_ids(actor_state, run_id)
        bystander_wake_after = _wake_ids(bystander_state, bystander_run_id)
        declaration = context_message_registry().resolve_visibility(CONTEXT_CHANGED)
        definitions = context_message_registry()

    assert isinstance(declaration.audience, ContextBroadcastAudience)
    assert isinstance(declaration.wake, WakeWhen)
    assert definitions.has_presentation(WORK_CREATED) is False
    assert actor_after == actor_before | {change_id}
    assert bystander_after == bystander_before
    assert actor_wake_after == actor_wake_before
    assert bystander_wake_after == bystander_wake_before


@pytest.mark.anyio
async def test_a_run_compression_fact_reaches_only_its_run_and_carries_its_lane(
    tmp_path: Path,
) -> None:
    """A native compression request is Run-local, quiet, and uses its lane."""

    async with native_external_runs(tmp_path) as opened:
        context_id, run_id = await _context_between_steps(opened)
        definitions: EffectiveMessageDefinitionRegistry = context_message_registry()
        actor_before = _delivery_ids(opened.contexts.resident_state(context_id), run_id)
        actor_wake_before = _wake_ids(
            opened.contexts.resident_state(context_id), run_id
        )

        request_id = await _request_compression(opened, context_id, run_id)

        state = opened.contexts.resident_state(context_id)
        actor_after = _delivery_ids(state, run_id)
        actor_wake_after = _wake_ids(state, run_id)
        lane = classify_inbox_lane(state, run_id, request_id, definitions)
        declaration = definitions.resolve_visibility(RUN_COMPRESSION_REQUESTED)

    assert isinstance(declaration.audience, OwnRunAudience)
    assert declaration.audience.field == "run_id"
    assert isinstance(declaration.wake, WakeNever)
    assert declaration.lane == FixedLane(mode=StepMode.COMPRESSION)
    assert actor_after == actor_before | {request_id}
    assert actor_wake_after == actor_wake_before
    assert lane is StepMode.COMPRESSION


@pytest.mark.anyio
async def test_context_and_run_lifecycle_facts_are_state_not_run_inbox_input(
    tmp_path: Path,
) -> None:
    """Run phase stays canonical state; the opening brief is the inbox item."""

    async with native_active_run(tmp_path) as (opened, context_id, run_id, _step_id):
        definitions = context_message_registry()
        context_opened = await _read_by_name(opened, context_id, CONTEXT_OPENED)
        started = await _read_by_name(opened, context_id, RUN_STARTED)
        opening_brief = await _read_by_name(opened, context_id, RUN_OPENING_BRIEF)
        state = opened.contexts.resident_state(context_id)
        delivered_names = _delivered_message_names(state, run_id)
        delivered_ids = _delivery_ids(state, run_id)
        run = state.run(run_id)

    assert len(context_opened) == 1
    assert len(started) == 1
    assert len(opening_brief) == 1
    assert definitions.has_presentation(CONTEXT_OPENED) is False
    assert definitions.has_presentation(RUN_STARTED) is False
    assert definitions.has_presentation(RUN_OPENING_BRIEF) is True
    assert run.started_at is not None
    assert context_opened[0][2].meta.id not in delivered_ids
    assert started[0][2].meta.id not in delivered_ids
    assert opening_brief[0][2].meta.id in delivered_ids
    assert RUN_OPENING_BRIEF in delivered_names


@pytest.mark.anyio
async def test_withdrawing_a_wait_commits_without_reaching_a_run(
    tmp_path: Path,
) -> None:
    """Wait withdrawal is canonical history without an Agent-facing message."""

    async with native_active_run(tmp_path) as (opened, context_id, run_id, _step_id):
        create, _work_created_id = _create_work_item(context_id)
        await opened.commands.submit(context_id, create, deadline=actor_test_deadline())
        await opened.commands.submit(
            context_id, _start_work_item(), deadline=actor_test_deadline()
        )
        register, registration_id = _register_wait(run_id)
        await opened.commands.submit(
            context_id, register, deadline=actor_test_deadline()
        )

        actor_before = _delivery_ids(opened.contexts.resident_state(context_id), run_id)
        withdraw, withdrawn_id = _withdraw_wait(registration_id)
        await opened.commands.submit(
            context_id, withdraw, deadline=actor_test_deadline()
        )

        actor_after = _delivery_ids(opened.contexts.resident_state(context_id), run_id)
        withdrawn = await _read_by_name(opened, context_id, WORK_WAIT_WITHDRAWN)
        registered = await _read_by_name(opened, context_id, WORK_WAIT_REGISTERED)
        definitions = context_message_registry()

    assert tuple(message.meta.id for _, _, message in withdrawn) == (withdrawn_id,)
    assert any(message.meta.id == registration_id for _, _, message in registered)
    assert definitions.has_presentation(WORK_WAIT_WITHDRAWN) is False
    assert definitions.has_presentation(WORK_WAIT_RESOLVED) is False
    assert withdrawn_id not in actor_after
    assert actor_after == actor_before


pytestmark = pytest.mark.contract_family("runtime.messaging")
