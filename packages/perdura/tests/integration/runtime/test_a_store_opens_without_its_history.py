"""A Context store opens with current state and loads its history on demand."""

from __future__ import annotations

import asyncio
from multiprocessing.connection import Connection
from pathlib import Path

import aiosqlite
import pytest
from helpers.aging_context import CONTEXT_ID, open_aging_context
from helpers.context_definitions import context_message_registry
from helpers.dated_receipt_history import WORKSPACES, dated_workspace
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.long_context_history import long_context
from helpers.native_aging_context import native_code_wake
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.infra.persistence.message_log.current_state_record import (
    read_current_state_partitions,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import (
    CONTEXT_HISTORY_PARTITIONS,
    assemble_context_state,
    assemble_current_context_state,
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.kernel.context.partitions.metadata import (
    CONTEXT_CODE_GOAL_REVISION,
    CONTEXT_METADATA,
)
from perdura.kernel.context.state import (
    ContextHistoryNotLoaded,
    ContextState,
    CurrentContextState,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateOwnerId,
)
from perdura.kernel.messaging.actor_state_partitions import CONTEXT_STATE_PARTITIONS
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

pytestmark = pytest.mark.contract_family("runtime.storage")

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("history-probe"),
)


def _aged() -> ContextState:
    # Four settled Runs of 60 Steps each, as the generated instance keeps them.
    fixture = long_context(runs=5, steps_per_run=60, messages_per_run=7)
    return dated_workspace(fixture, WORKSPACES[0], 60)[0]


@pytest.mark.anyio
async def test_native_history_opens_at_its_current_state(tmp_path: Path) -> None:
    async with open_aging_context(tmp_path) as context:
        for number in range(12):
            await native_code_wake(context, f"wake-{number}")
        live = await context.actor.complete_state()
        definitions = context.definitions
        assert len(live.code_runs.records) == 12
        assert len(live.code_runs.turns) == 24
        assert not live.steps

    store = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(CONTEXT_ID)),
    )
    try:
        current_read = await store.read_current_state()
        current = assemble_current_context_state(current_read)
        complete = assemble_context_state(await store.read_complete_state())
    finally:
        await store.close()

    assert not any(
        record.partition in CONTEXT_HISTORY_PARTITIONS
        for record in current_read.records
    )
    assert current == complete.current_view()
    assert complete.code_runs == live.code_runs
    assert complete.context_sections == live.context_sections
    assert complete.inbox == live.inbox
    assert not complete.steps


def _fact(state: ContextState, name: str) -> Message:
    return Message(
        meta=MessageMeta(
            name=CONTEXT_OPENED,
            id=MessageId(name),
            at=OccurredAt(9999),
            source=_SOURCE,
        ),
        data=ContextOpened(
            context_id=state.record.context_id,
            provisioning_message_id=MessageId("provisioned"),
            responsible_endpoint_id=context_endpoint_id(state.record.context_id),
        ),
    )


async def _write(path: Path, state: ContextState) -> None:
    owner = ActorStateOwnerId(str(state.record.context_id))
    empty = ContextState(
        record=state.record.model_copy(
            update={"opened_message_id": None, "responsible_endpoint_id": None}
        )
    )
    store = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=owner,
        initial_plan=plan_initial_context_state(empty),
    )
    try:
        await _commit(store, empty, state, "aged")
    finally:
        await store.close()


async def _commit(
    store: SQLiteMessageLog, previous: ContextState, resulting: ContextState, name: str
) -> None:
    await store.commit_batch(
        command_id=CommandId(name),
        command_name=CommandName("history.probe"),
        command_fingerprint=CommandFingerprint(name[0] * 64),
        messages=(_fact(previous, name),),
        next_state=resulting,
        state_plan=plan_context_state_commit(
            previous,
            resulting,
            resulting_position=LogPosition(previous.log_position + 1),
            owner_id=store.owner_id,
        ),
    )


async def _open(path: Path, state: ContextState) -> SQLiteMessageLog:
    return await SQLiteMessageLog.open(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(state.record.context_id)),
        validate_history=False,
        existing_only=True,
    )


def _reassigned(state: ContextState) -> ContextState:
    """The aged state with its latest Step moved to another Work item."""

    latest = state.current_steps[-1]
    other = next(
        item.work_item_id
        for item in state.work.items
        if item.work_item_id not in latest.work_item_ids
    )
    return state.with_step_work(
        latest.model_copy(update={"work_item_ids": (other,)})
    ).model_copy(update={"log_position": LogPosition(state.log_position + 1)})


@pytest.mark.anyio
async def test_a_selected_read_omits_every_other_partition(tmp_path: Path) -> None:
    source = _aged()
    plan = plan_initial_context_state(
        ContextState(
            record=source.record.model_copy(
                update={"opened_message_id": None, "responsible_endpoint_id": None}
            )
        )
    )
    path = tmp_path / "older-domain.db"
    store = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=plan.owner_id,
        initial_plan=plan,
    )
    await store.close()
    materialization = read_current_state_partitions(
        path,
        scope=MessageScope.CONTEXT,
        partitions=(CONTEXT_METADATA.partition,),
    )
    assert set(materialization.omitted_partitions) == (
        set(CONTEXT_STATE_PARTITIONS) - {CONTEXT_METADATA.partition}
    )
    assert {record.partition for record in materialization.records} == {
        CONTEXT_METADATA.partition
    }
    # A Context whose goal never changed keeps no revision record.
    assert not CONTEXT_CODE_GOAL_REVISION.holds_records(materialization)


@pytest.mark.anyio
async def test_current_state_is_what_its_history_rebuilds(tmp_path: Path) -> None:
    aged = _aged()
    path = tmp_path / "domain.db"
    await _write(path, aged)
    store = await _open(path, aged)
    try:
        current_read = await store.read_current_state()
        complete = assemble_context_state(await store.read_complete_state())
    finally:
        await store.close()

    assert current_read.root is not None
    assert current_read.omitted_partitions == tuple(
        descriptor.partition
        for descriptor in current_read.root.partitions
        if descriptor.partition in CONTEXT_HISTORY_PARTITIONS
    )
    assert not any(
        record.partition in CONTEXT_HISTORY_PARTITIONS
        for record in current_read.records
    )
    current = assemble_current_context_state(current_read)
    assert isinstance(current, CurrentContextState)
    # The saved current state equals the one rebuilt from the whole history.
    assert current == complete.current_view()
    assert complete.steps == aged.steps
    assert complete.operations == aged.operations
    # Current state keeps what its reads name: each Run's latest Step and each
    # Work item's first and latest Step, not the history between them.
    kept = {step.step_id for step in current.current_steps}
    assert {run.step_ids[-1] for run in complete.runs} <= kept
    for item in complete.work.items:
        scoped = [
            step for step in complete.steps if item.work_item_id in step.work_item_ids
        ]
        assert {scoped[0].step_id, scoped[-1].step_id} <= kept
    assert len(kept) < 20
    assert len(complete.steps) == 240
    with pytest.raises(ContextHistoryNotLoaded):
        _ = current.steps
    with pytest.raises(ContextHistoryNotLoaded):
        _ = current.operations.operations
    # An Operation it holds is answered by id. Whether it lacks another one or
    # none was requested is history.
    held = {item.operation_id for item in current.current_operations.operations}
    lacking = [
        item for item in aged.operations.operations if item.operation_id not in held
    ]
    assert lacking
    for operation in aged.operations.operations:
        if operation.operation_id in held:
            assert current.operations.get(operation.operation_id) is not None
    with pytest.raises(ContextHistoryNotLoaded):
        current.operations.get(lacking[0].operation_id)


def _crash_writer(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        aged = _aged()
        path = root / "domain.db"
        store = await _open(path, aged)
        previous = assemble_context_state(await store.read_complete_state())
        commit = aiosqlite.Connection.commit

        async def commit_at_cut(database: aiosqlite.Connection) -> None:
            rows = await database.execute_fetchall(
                "SELECT COUNT(*) FROM message_log WHERE message_id = 'crash'"
            )
            if rows and rows[0][0]:
                # The fact and the snapshot share one transaction: the process
                # dies after the fact is written and before anything commits.
                hold_host_at_cut(connection, str(rows[0][0]).encode())
            await commit(database)

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(aiosqlite.Connection, "commit", commit_at_cut)
            await _commit(store, previous, _reassigned(previous), "crash")
        raise AssertionError("The commit missed its cut")

    asyncio.run(run())


@pytest.mark.anyio
async def test_a_crash_between_fact_and_snapshot_reopens_correct(
    tmp_path: Path,
) -> None:
    aged = _aged()
    path = tmp_path / "domain.db"
    await _write(path, aged)
    store = await _open(path, aged)
    before = assemble_context_state(await store.read_complete_state())
    await store.close()

    written = await kill_host_at_cut(_crash_writer, tmp_path, "before-commit")
    assert written == b"1"

    store = await _open(path, aged)
    try:
        assert await store.get(MessageId("crash")) is None
        current = assemble_current_context_state(await store.read_current_state())
        complete = assemble_context_state(await store.read_complete_state())
        assert complete == before
        assert current == before.current_view()
        # The interrupted Command commits whole when it runs again.
        expected = _reassigned(before)
        await _commit(store, before, expected, "crash")
        assert await store.get(MessageId("crash")) is not None
        current = assemble_current_context_state(await store.read_current_state())
        complete = assemble_context_state(await store.read_complete_state())
    finally:
        await store.close()
    assert complete.steps == expected.steps
    assert current == complete.current_view()
    assert current.current_steps[-1].work_item_ids == (
        expected.current_steps[-1].work_item_ids
    )
