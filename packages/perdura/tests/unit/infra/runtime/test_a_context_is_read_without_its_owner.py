"""A Context's rows answer whether its owner is open, closed or failed."""

import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import anyio
import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.held_loop_clock import HeldLoopClock, held_loop_clock
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.syscall_budget import (
    RESERVE_SECONDS,
    SyscallBudget,
    SyscallCeiling,
    syscall_ceiling,
)
from perdura.abi.observability import ContextOwnerFailure
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_row_reads import abandonable_reads
from perdura.app.task_permissions import TaskPermissionsRuntime, read_task_permissions
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.runtime.abandoned_reads import AbandonedReads
from perdura.infra.runtime.context_supervisor import (
    ContextActorArtifacts,
    ContextSupervisor,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import SETTINGS, ContextTransaction
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
)

_PROVISIONED = MessageId("provisioned")
_CALL_SECONDS = 1.0
_CODE_SECONDS = 100.0


def _no_owner(_rows: RowReader) -> None:
    """Whoever opens an owner checks its packages, and these reads open none."""

    raise AssertionError("A read opened an owner")


def _entry(
    context_id: ContextId, parent: ContextId | None = None
) -> ContextDirectoryEntry:
    return ContextDirectoryEntry(
        intent=ContextProvisioningIntent(
            context_id=context_id,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            operation_id=OperationId(f"created-{context_id}"),
            instructions="",
            initial_responsible=responsible_descriptor(context_id),
            initial_declarations=ContextDeclarations(),
            parent_endpoint=None if parent is None else responsible_descriptor(parent),
        ),
        provisioning_message_id=MessageId(f"{_PROVISIONED}-{context_id}"),
        phase=ContextProvisioningPhase.READY,
        opened_message_id=MessageId("opened"),
    )


async def _context(root: Path) -> tuple[ContextStore, ContextSupervisor]:
    """A Context's store with its writer, and a supervisor that opened nothing."""

    path = context_store_path(root, CONTEXT)
    path.parent.mkdir(parents=True)
    store = await open_context_store(path)
    entry = _entry(CONTEXT)
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={"provisioning_message_id": entry.provisioning_message_id}
            )
        )
    )
    supervisor = ContextSupervisor(
        instance_root=root,
        activity=LogAdvanceHub(location="test activity"),
        directory=lambda: ContextDirectory(
            personal_context_id=CONTEXT,
            entries=(entry, _entry(ContextId("lost"), CONTEXT)),
        ),
        artifacts=ContextActorArtifacts(
            commands={},
            message_definitions=context_message_registry(),
            require_packages=_no_owner,
        ),
        clock=lambda: OccurredAt(1.0),
        mailbox_capacity=1,
        command_timeout_seconds=5,
        shutdown_timeout_seconds=5,
        diagnostics=BindableRuntimeDiagnosticSink(),
    )
    return store, supervisor


def _titled(title: str):
    def write(tx: ContextTransaction) -> None:
        tx.put(tx.context.model_copy(update={"title": title}))

    return write


def _title(rows: ContextRows) -> str | None:
    return rows.context.title


async def test_a_read_sees_each_commit_and_needs_no_open_owner(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    before = await contexts.now(CONTEXT)
    seen_inside: list[str | None] = []

    def rename(tx: ContextTransaction) -> None:
        _titled("Garden")(tx)
        # Another reader meets the open transaction: no wait, nothing of it.
        seen_inside.append(read_context_rows(store.log.path, CONTEXT, _title))

    await store.step(rename)
    now = await contexts.now(CONTEXT)
    assert seen_inside == [None]
    assert now.record.title == "Garden"
    assert now.position > before.position

    await store.log.close()
    assert await contexts.now(CONTEXT) == now


@contextmanager
def _call_of_a_plugin(clock: HeldLoopClock) -> Iterator[anyio.CancelScope]:
    """A call with one second of its own, inside code that has a hundred."""

    budget = SyscallBudget(
        ceiling=SyscallCeiling.INLINE,
        remaining_seconds=_CODE_SECONDS + RESERVE_SECONDS,
        available_seconds=_CODE_SECONDS,
        allowed_seconds=_CALL_SECONDS,
    )
    with (
        anyio.move_on_after(_CALL_SECONDS) as scope,
        syscall_ceiling(scope, budget, entered_at=clock()),
    ):
        yield scope


async def test_reading_rows_takes_nothing_from_the_time_of_a_call(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    with held_loop_clock() as clock:

        def slowly(rows: ContextRows) -> str | None:
            clock.advance(3 * _CALL_SECONDS)
            return _title(rows)

        left = 0.0
        with _call_of_a_plugin(clock) as scope:
            for _ in range(2):
                await contexts.read(CONTEXT, slowly)
                await anyio.sleep(0)
            left = scope.deadline - clock()
            # What the call waits for outside the runtime counts as before.
            clock.advance(1.1 * _CALL_SECONDS)
            await anyio.sleep_forever()
        assert left == pytest.approx(_CALL_SECONDS)
        assert scope.cancelled_caught
    await store.log.close()


async def test_a_read_at_once_takes_nothing_from_the_time_of_a_call(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    with held_loop_clock() as clock:

        def slowly(rows: ContextRows) -> str | None:
            clock.advance(3 * _CALL_SECONDS)
            return _title(rows)

        with _call_of_a_plugin(clock) as scope:
            for _ in range(2):
                contexts.read_at_once(CONTEXT, slowly)
                await anyio.sleep(0)
            assert scope.deadline == pytest.approx(clock() + _CALL_SECONDS)
            # A thread of the call reads too, and moves no limit from there.
            await anyio.to_thread.run_sync(contexts.read_at_once, CONTEXT, _title)
            assert scope.deadline == pytest.approx(clock() + _CALL_SECONDS)
        assert not scope.cancelled_caught
    await store.log.close()


async def test_rows_read_at_the_same_time_are_left_out_once(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    with held_loop_clock() as clock:
        both_read = threading.Barrier(
            2, action=lambda: clock.advance(3 * _CALL_SECONDS)
        )

        def together(rows: ContextRows) -> str | None:
            both_read.wait(timeout=30)
            return _title(rows)

        with _call_of_a_plugin(clock) as scope:
            async with anyio.create_task_group() as reads:
                reads.start_soon(contexts.read, CONTEXT, together)
                reads.start_soon(contexts.read, CONTEXT, together)
            assert scope.deadline == pytest.approx(clock() + _CALL_SECONDS)
        assert not scope.cancelled_caught
    await store.log.close()


async def test_a_call_stuck_in_a_read_ends_with_the_time_of_its_code(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    with held_loop_clock() as clock:

        def stuck(rows: ContextRows) -> str | None:
            clock.advance(1.1 * _CODE_SECONDS)
            return _title(rows)

        with _call_of_a_plugin(clock) as scope:
            await contexts.read(CONTEXT, stuck)
            await anyio.sleep_forever()
        assert scope.cancelled_caught
    await store.log.close()


async def test_a_refusal_of_the_question_is_the_answer(tmp_path) -> None:
    store, contexts = await _context(tmp_path)

    def refuse(rows: ContextRows) -> None:
        raise ContextCommandRefused("not for you")

    with pytest.raises(ContextCommandRefused, match="not for you"):
        await contexts.read(CONTEXT, refuse)
    await store.log.close()


async def test_an_unreadable_store_fails_its_reader_alone(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    await store.step(lambda tx: tx.put(ExecutionSettings()))

    with pytest.raises(ContextRuntimeUnavailableError) as absent:
        await contexts.read(ContextId("lost"), _title)
    assert absent.value.failure is ContextOwnerFailure.STORE_FAILED

    with sqlite3.connect(store.log.path) as connection:
        connection.execute("UPDATE object SET body = '{}' WHERE kind = 'settings'")
    connection.close()
    with pytest.raises(ContextRuntimeUnavailableError) as damaged:
        await contexts.read(CONTEXT, lambda rows: rows.get(SETTINGS, "singleton"))
    assert damaged.value.failure is ContextOwnerFailure.RECORDS_INVALID
    assert damaged.value.context_id == CONTEXT

    # What does not touch the damaged row still reads.
    assert await contexts.read(CONTEXT, _title) is None
    await store.log.close()


class _SlowStore:
    """A question that ends only once its store answers."""

    def __init__(self) -> None:
        self.answers = threading.Event()
        self.ended = threading.Event()

    @contextmanager
    def held(self) -> Iterator[None]:
        try:
            yield
        finally:
            self.answers.set()

    def __call__(self, rows: ContextRows) -> str | None:
        try:
            # Bounded, so a caller that waits for this thread fails its test.
            self.answers.wait(10)
            return rows.context.title
        finally:
            self.ended.set()


async def test_a_reader_with_a_time_limit_leaves_a_slow_store_behind(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    slow = _SlowStore()
    with slow.held():
        with pytest.raises(TimeoutError), abandonable_reads(), anyio.fail_after(0.1):
            await contexts.read(CONTEXT, slow)
        assert not slow.ended.is_set()

        # No second thread waits on the store that has not answered the first.
        with pytest.raises(TimeoutError, match="has not ended"), abandonable_reads():
            await contexts.read(CONTEXT, _title)
        # Another Context's store is asked as before.
        with pytest.raises(ContextRuntimeUnavailableError), abandonable_reads():
            await contexts.read(ContextId("lost"), _title)
        # So is this one, by a reader who waits for its answer.
        assert await contexts.read(CONTEXT, _title) is None

        slow.answers.set()
        await anyio.to_thread.run_sync(slow.ended.wait)
        while True:
            try:
                with abandonable_reads():
                    assert await contexts.read(CONTEXT, _title) is None
                break
            except TimeoutError:
                # Its thread has answered and is about to say so.
                await anyio.sleep(0)
    await store.log.close()


async def test_only_so_many_reads_are_left_behind() -> None:
    reads = AbandonedReads(limit=2)
    answers = threading.Event()
    asked: list[str] = []

    def answer() -> None:
        asked.append("asked")
        answers.wait(10)

    try:
        for name in ("one", "two"):
            with pytest.raises(TimeoutError), anyio.fail_after(0.1):
                await reads.run(ContextId(name), answer)
        with pytest.raises(TimeoutError, match="has not ended"):
            await reads.run(ContextId("three"), answer)
        assert len(asked) == 2
    finally:
        answers.set()


async def test_the_permission_listing_waits_for_no_slow_store(tmp_path) -> None:
    store, contexts = await _context(tmp_path)
    slow = _SlowStore()

    class _Runtime:
        async def snapshot_directory(
            self, call_context: BoundaryCallContext
        ) -> ContextDirectory:
            return ContextDirectory(
                personal_context_id=CONTEXT, entries=(_entry(CONTEXT),)
            )

        async def read[AnswerT](
            self,
            call: BoundaryCallContext,
            context_id: ContextId,
            question: Callable[[ContextRows], AnswerT],
        ) -> AnswerT:
            def slowly(rows: ContextRows) -> AnswerT:
                slow(rows)
                return question(rows)

            return await contexts.read(context_id, slowly)

    with slow.held():
        listed = await read_task_permissions(
            cast("TaskPermissionsRuntime", _Runtime()),
            BoundaryCallContext(
                request_id=RequestId("slow-listing"),
                principal_id=PrincipalId("local:operator"),
                capabilities=frozenset(),
                source_plane=BoundarySourcePlane.PUBLIC,
                trace_context=BoundaryTraceContext(),
            ),
            read_timeout_seconds=0.1,
        )
        assert not slow.ended.is_set()
    assert [item.context_id for item in listed.unavailable] == [CONTEXT]
    await store.log.close()
