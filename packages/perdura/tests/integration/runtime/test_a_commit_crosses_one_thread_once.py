"""A MessageLog commit crosses threads, and runs statements, a bounded number of times.

Every SQLite statement, fetch, and cursor close runs on the one worker thread
aiosqlite owns for the connection, and every submission to that thread is a
round trip the event loop waits for. Inside that thread, `sqlite3` releases
the GIL around each statement it steps. Under GIL contention each round trip
and each released statement costs about one switch interval, so the number of
submissions and of statements a commit makes is its latency floor. The
contract here counts both on a real store: each is the same small number for a
one-record commit and for one that writes dozens of Messages and records.
Nothing here measures time.
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path

import aiosqlite
import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log import sqlite as sqlite_adapter
from perdura.infra.persistence.message_log.operation import run_on_connection_thread
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import (
    ActorStateCommitPlan,
    ActorStateOwnerId,
    ActorStatePartitionDelta,
    ActorStateRecordKey,
    ActorStateRecordValue,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

# Two partitions every Context store declares, written with an arbitrary record
# payload: the store checks record integrity and counts, never domain meaning.
_FIRST = ActorStatePartition.CONTEXT_DELIVERY
_SECOND = ActorStatePartition.CONTEXT_OPERATION


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _registry() -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=parse_message_name("test.recorded"),
            scope=MessageScope.CONTEXT,
            payload=_Payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    registry.close()
    resolver, _installer = compose_effective_message_definition_registry(registry)
    return resolver


def _message(message_id: str, value: int, *, caused_by: str | None = None) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("test.recorded"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("context-actor"),
            ),
            at=OccurredAt(float(value)),
            caused_by=None if caused_by is None else MessageId(caused_by),
        ),
        data=_Payload(value=value),
    )


def _record(
    partition: ActorStatePartition, key: str, ordinal: int
) -> ActorStateRecordValue:
    return ActorStateRecordValue.capture(
        partition=partition,
        record_key=actor_state_record_key(key),
        ordinal=ordinal,
        payload=_Payload(value=ordinal),
    )


class _Crossings:
    """Every callable submitted to an aiosqlite connection's worker thread."""

    def __init__(self) -> None:
        self.count = 0


@contextmanager
def _count_crossings(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Crossings]:
    crossings = _Crossings()

    def counted(function):
        def submit(*args, **kwargs):
            crossings.count += 1
            return function(*args, **kwargs)

        return submit

    # Each public driver call queues one worker operation; the adapter's
    # public work-unit port queues its synchronous transaction as one unit.
    monkeypatch.setattr(
        sqlite_adapter,
        "run_on_connection_thread",
        counted(sqlite_adapter.run_on_connection_thread),
    )
    for owner, names in (
        (
            aiosqlite.Connection,
            (
                "execute",
                "executemany",
                "executescript",
                "execute_fetchall",
                "execute_insert",
                "commit",
                "rollback",
                "cursor",
            ),
        ),
        (
            aiosqlite.Cursor,
            ("execute", "executemany", "fetchone", "fetchmany", "fetchall", "close"),
        ),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, counted(getattr(owner, name)))
    yield crossings


# BEGIN IMMEDIATE, one read of everything the checks need, the Message
# insert, the partition, record-delete, record, and root writes, and COMMIT.
_STATEMENTS_PER_COMMIT = 8
# BEGIN IMMEDIATE, the read that finds the stored receipt, and ROLLBACK.
_STATEMENTS_PER_REPLAY = 3


class _Statements:
    """Every SQL statement SQLite starts on the log's connection."""

    def __init__(self) -> None:
        self.executed: list[str] = []


async def _trace_statements(connection: aiosqlite.Connection) -> _Statements:
    statements = _Statements()

    def install(connection: sqlite3.Connection) -> None:
        connection.set_trace_callback(statements.executed.append)

    await run_on_connection_thread(connection, install)
    return statements


@pytest.fixture
async def log(tmp_path: Path) -> AsyncIterator[SQLiteMessageLog]:
    """A real Context-scope store, closed even when an assertion fails.

    An unclosed aiosqlite connection keeps its non-daemon worker thread alive,
    which would hold the test process open after a failure.
    """

    context_id = ContextId("test-context")
    initial = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Commit crossings",
            instructions="Commit Messages and records atomically",
        ),
    )
    message_log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=plan_initial_context_state(initial),
    )
    try:
        yield message_log
    finally:
        await message_log.close()


async def _commit(
    log: SQLiteMessageLog,
    *,
    command_id: str,
    expected_position: LogPosition,
    messages: tuple[Message, ...],
    deltas: tuple[ActorStatePartitionDelta, ...],
    required: tuple[ActorStatePartition, ...],
) -> AppendReceipt:
    return await log.commit_batch(
        command_id=CommandId(command_id),
        command_name=CommandName("tests.crossings"),
        command_fingerprint=CommandFingerprint("c" * 64),
        messages=messages,
        state_plan=ActorStateCommitPlan(
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
            expected_position=expected_position,
            resulting_position=LogPosition(expected_position + len(messages)),
            required_partitions=required,
            partition_deltas=deltas,
        ),
    )


@pytest.mark.anyio
async def test_a_small_and_a_large_commit_cross_the_same_bounded_number_of_times(
    log_connections,
    log: SQLiteMessageLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COT-A-SMALL-AND-A-LARGE-COMMIT-CROSS-ALIKE; CFS-A-SMALL-AND-A-LARGE-COMMIT-RUN-ALIKE."""

    root = (await log.read_current_state()).root
    assert root is not None
    required = tuple(descriptor.partition for descriptor in root.partitions)

    # Seed ten records in each partition, so the large commit below updates
    # existing keys, appends new ones, and deletes some.
    seeded = await _commit(
        log,
        command_id="seed",
        expected_position=LogPosition(0),
        messages=(_message("seed-0", 0),),
        deltas=(
            ActorStatePartitionDelta(
                partition=_FIRST,
                record_count=10,
                upserts=tuple(_record(_FIRST, f"a-{i}", i) for i in range(10)),
            ),
            ActorStatePartitionDelta(
                partition=_SECOND,
                record_count=10,
                upserts=tuple(_record(_SECOND, f"b-{i}", i) for i in range(10)),
            ),
        ),
        required=required,
    )

    statements = await _trace_statements(log_connections[log])
    with _count_crossings(monkeypatch) as crossings:
        small = await _commit(
            log,
            command_id="small",
            expected_position=seeded.last_position,
            messages=(_message("small-0", 100, caused_by="seed-0"),),
            deltas=(
                ActorStatePartitionDelta(
                    partition=_FIRST,
                    record_count=11,
                    upserts=(_record(_FIRST, "a-new", 10),),
                ),
            ),
            required=required,
        )
        small_crossings = crossings.count
        small_statements = len(statements.executed)

        crossings.count = 0
        statements.executed.clear()
        large_messages = tuple(
            _message(
                f"large-{i}",
                200 + i,
                caused_by="small-0" if i == 0 else f"large-{i - 1}",
            )
            for i in range(40)
        )
        large = await _commit(
            log,
            command_id="large",
            expected_position=small.last_position,
            messages=large_messages,
            deltas=(
                ActorStatePartitionDelta(
                    partition=_FIRST,
                    # 11 stored - 5 deleted + 25 appended; the 6 kept are
                    # rewritten to close the ordinal gap the deletes left.
                    record_count=31,
                    upserts=(
                        *(_record(_FIRST, f"a-{i}", i - 5) for i in range(5, 10)),
                        _record(_FIRST, "a-new", 5),
                        *(_record(_FIRST, f"a-more-{i}", 6 + i) for i in range(25)),
                    ),
                    deletes=tuple(actor_state_record_key(f"a-{i}") for i in range(5)),
                ),
                ActorStatePartitionDelta(
                    partition=_SECOND,
                    # 10 stored + 30 appended; 0 deleted.
                    record_count=40,
                    upserts=tuple(
                        _record(_SECOND, f"b-more-{i}", 10 + i) for i in range(30)
                    ),
                ),
            ),
            required=required,
        )
        large_crossings = crossings.count
        large_statements = len(statements.executed)

        crossings.count = 0
        statements.executed.clear()
        replayed = await _commit(
            log,
            command_id="large",
            expected_position=small.last_position,
            messages=large_messages,
            deltas=(),
            required=required,
        )
        replay_crossings = crossings.count
        replay_statements = len(statements.executed)

    assert (small_crossings, large_crossings, replay_crossings) == (2, 2, 1)
    assert small_statements <= _STATEMENTS_PER_COMMIT
    assert large_statements <= _STATEMENTS_PER_COMMIT
    assert replay_statements <= _STATEMENTS_PER_REPLAY
    assert replayed == large

    materialization = await log.read_complete_state()
    assert materialization.root is not None
    counts = {
        descriptor.partition: descriptor.record_count
        for descriptor in materialization.root.partitions
    }
    stored: dict[ActorStatePartition, set[ActorStateRecordKey]] = {}
    for record in materialization.records:
        stored.setdefault(record.partition, set()).add(record.record_key)
    assert stored[_FIRST] == {
        actor_state_record_key(key)
        for key in (
            *(f"a-{i}" for i in range(5, 10)),
            "a-new",
            *(f"a-more-{i}" for i in range(25)),
        )
    }
    assert counts[_FIRST] == len(stored[_FIRST])
    assert counts[_SECOND] == len(stored[_SECOND]) == 40


@pytest.mark.anyio
async def test_a_write_larger_than_one_statement_commits_whole(
    log_connections,
    log: SQLiteMessageLog,
) -> None:
    """CFS-A-WRITE-LARGER-THAN-ONE-STATEMENT-COMMITS-WHOLE."""

    root = (await log.read_current_state()).root
    assert root is not None
    required = tuple(descriptor.partition for descriptor in root.partitions)

    # A Message row binds 13 values and a record row 6, so a limit of 20
    # leaves one Message and three records per statement.
    def lower_variable_limit(connection: sqlite3.Connection) -> None:
        connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)

    await run_on_connection_thread(log_connections[log], lower_variable_limit)
    statements = await _trace_statements(log_connections[log])
    messages = tuple(
        _message(f"split-{i}", i, caused_by=None if i == 0 else f"split-{i - 1}")
        for i in range(7)
    )
    receipt = await _commit(
        log,
        command_id="split",
        expected_position=LogPosition(0),
        messages=messages,
        deltas=(
            ActorStatePartitionDelta(
                partition=_FIRST,
                record_count=10,
                upserts=tuple(_record(_FIRST, f"a-{i}", i) for i in range(10)),
            ),
        ),
        required=required,
    )

    assert len(statements.executed) > _STATEMENTS_PER_COMMIT
    assert receipt == AppendReceipt(
        first_position=LogPosition(1),
        last_position=LogPosition(7),
        message_ids=tuple(message.meta.id for message in messages),
    )
    for position, message in enumerate(messages, start=1):
        stored = await log.get(message.meta.id)
        assert stored is not None
        assert stored[0] == LogPosition(position)
    materialization = await log.read_complete_state()
    assert materialization.root is not None
    assert {
        record.record_key
        for record in materialization.records
        if record.partition is _FIRST
    } == {actor_state_record_key(f"a-{i}") for i in range(10)}
    assert {
        descriptor.partition: descriptor.record_count
        for descriptor in materialization.root.partitions
    }[_FIRST] == 10


@pytest.mark.anyio
async def test_each_command_path_read_crosses_once(
    log: SQLiteMessageLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COT-THE-COMMAND-PATH-READS-CROSS-ONCE."""

    root = (await log.read_current_state()).root
    assert root is not None
    await _commit(
        log,
        command_id="seed",
        expected_position=LogPosition(0),
        messages=(_message("seed-0", 0), _message("seed-1", 1)),
        deltas=(),
        required=tuple(descriptor.partition for descriptor in root.partitions),
    )

    observed: dict[str, int] = {}
    with _count_crossings(monkeypatch) as crossings:
        crossings.count = 0
        receipt = await log.read_command_receipt(CommandId("seed"))
        observed["read_command_receipt"] = crossings.count
        crossings.count = 0
        high_water = await log.high_water()
        observed["high_water"] = crossings.count
        crossings.count = 0
        await log.read_current_state()
        observed["read_current_state"] = crossings.count

    assert receipt is not None
    assert high_water == LogPosition(2)
    assert observed == {
        "read_command_receipt": 1,
        "high_water": 1,
        "read_current_state": 1,
    }


pytestmark = pytest.mark.contract_family("runtime.storage")


@pytest.fixture
def log_connections(monkeypatch: pytest.MonkeyPatch):
    """Retain the connections supplied at the public adapter constructor."""
    connections: dict[SQLiteMessageLog, aiosqlite.Connection] = {}
    initialize = SQLiteMessageLog.__init__

    def record(log, *, connection, **arguments):
        initialize(log, connection=connection, **arguments)
        connections[log] = connection

    monkeypatch.setattr(SQLiteMessageLog, "__init__", record)
    return connections
