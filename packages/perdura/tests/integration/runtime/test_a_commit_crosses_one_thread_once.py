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
from perdura.kernel.context.first_rows import write_first_rows
from perdura.kernel.context.models import ContextDeclarations, ContextMetadata
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.messaging.command import Command, CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import (
    KindTable,
    RowKind,
    RowStore,
    Transaction,
)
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


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


class _Note(BaseModel):
    """A row written with an arbitrary body: the store checks no domain meaning."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    value: int


_NOTE = RowKind("note", (_Note,), lambda note: (note.key,))


class _Task(_Note):
    """A row that is found by two values, both of which change with it."""


_TASK = RowKind(
    "task",
    (_Task,),
    lambda task: (task.key,),
    lookups={
        "value": lambda task: str(task.value),
        "open": lambda task: None if task.value else "1",
    },
)


class _Notes(Transaction):
    kinds = KindTable(_NOTE, _TASK)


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
    resolver = EffectiveMessageDefinitionRegistry(registry)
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


# BEGIN IMMEDIATE, the read of the log's position and an earlier receipt, one
# read of everything the checks need, the deletes and the insert of lookup
# values, the row writes, the Message insert, and COMMIT.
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

    record = ContextMetadata(
        context_id=ContextId("test-context"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Commit crossings",
        instructions="Commit Messages and records atomically",
    )
    message_log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId("test-context"),
        first_rows=lambda rows: write_first_rows(
            ContextTransaction(rows, LogPosition(0)), record, ContextDeclarations()
        ),
    )
    try:
        yield message_log
    finally:
        await message_log.close()


async def _commit(
    log: SQLiteMessageLog,
    *,
    command_id: str,
    messages: tuple[Message, ...],
    puts: tuple[_Note, ...] = (),
    deletes: tuple[str, ...] = (),
) -> AppendReceipt:
    def run(store: RowStore, position: LogPosition) -> _Notes:
        tx = _Notes(store, position)
        if deletes:
            tx.delete(*(note for note in tx.all(_NOTE) if note.key in deletes))
        tx.put(*puts)
        for message in messages:
            tx.append(message)
        return tx

    committed = await log.execute(
        Command(
            command_id=CommandId(command_id),
            name=CommandName("tests.crossings"),
            data=_Payload(value=0),
        ),
        CommandFingerprint("c" * 64),
        run,
    )
    return committed.receipt


async def _keys(log: SQLiteMessageLog) -> set[str]:
    return await log.read_rows(
        lambda rows, position: {note.key for note in _Notes(rows, position).all(_NOTE)}
    )


@pytest.mark.anyio
async def test_a_small_and_a_large_commit_cross_the_same_bounded_number_of_times(
    log_connections,
    log: SQLiteMessageLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COT-A-SMALL-AND-A-LARGE-COMMIT-CROSS-ALIKE; CFS-A-SMALL-AND-A-LARGE-COMMIT-RUN-ALIKE."""

    # Seed twenty rows, so the large commit below updates existing keys,
    # appends new ones, and deletes some.
    seeded = await _commit(
        log,
        command_id="seed",
        messages=(_message("seed-0", 0),),
        puts=tuple(
            _Note(key=f"{group}-{i}", value=i) for group in "ab" for i in range(10)
        ),
    )

    statements = await _trace_statements(log_connections[log])
    with _count_crossings(monkeypatch) as crossings:
        small = await _commit(
            log,
            command_id="small",
            messages=(_message("small-0", 100, caused_by="seed-0"),),
            puts=(_Note(key="a-new", value=10),),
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
            messages=large_messages,
            puts=(
                *(_Note(key=f"a-{i}", value=i - 5) for i in range(5, 10)),
                _Note(key="a-new", value=5),
                *(_Note(key=f"a-more-{i}", value=6 + i) for i in range(25)),
                *(_Note(key=f"b-more-{i}", value=10 + i) for i in range(30)),
            ),
            deletes=tuple(f"a-{i}" for i in range(5)),
        )
        large_crossings = crossings.count
        large_statements = len(statements.executed)

        crossings.count = 0
        statements.executed.clear()
        replayed = await _commit(log, command_id="large", messages=large_messages)
        replay_crossings = crossings.count
        replay_statements = len(statements.executed)

    assert small.first_position == seeded.last_position + 1
    assert replayed == large
    assert await _keys(log) == {
        *(f"a-{i}" for i in range(5, 10)),
        "a-new",
        *(f"a-more-{i}" for i in range(25)),
        *(f"b-{i}" for i in range(10)),
        *(f"b-more-{i}" for i in range(30)),
    }
    assert (small_crossings, large_crossings, replay_crossings) == (2, 2, 1)
    assert replay_statements <= _STATEMENTS_PER_REPLAY
    assert small_statements <= _STATEMENTS_PER_COMMIT
    assert large_statements <= _STATEMENTS_PER_COMMIT


@pytest.mark.anyio
async def test_a_changed_row_costs_what_a_thousand_changed_rows_cost(
    log_connections,
    log: SQLiteMessageLog,
) -> None:
    async def statements_for(rows: int) -> list[int]:
        """What it costs to add, to change and to repeat this many rows."""

        costs: list[int] = []
        for step, value in enumerate((0, 1, 1)):
            statements.executed.clear()
            await _commit(
                log,
                command_id=f"{rows}-{step}",
                messages=(_message(f"{rows}-{step}", step),),
                puts=tuple(_Task(key=f"{rows}-{i}", value=value) for i in range(rows)),
            )
            costs.append(len(statements.executed))
        return costs

    statements = await _trace_statements(log_connections[log])
    one = await statements_for(1)
    assert await statements_for(1_000) == one
    assert max(one) <= _STATEMENTS_PER_COMMIT
    found = await log.read_rows(
        lambda rows, position: {
            value: len(_Notes(rows, position).where(_TASK, *value))
            for value in (("value", "0"), ("open", "1"), ("value", "1"))
        }
    )
    assert found == {("value", "0"): 0, ("open", "1"): 0, ("value", "1"): 1_001}


@pytest.mark.anyio
async def test_a_write_larger_than_one_statement_commits_whole(
    log_connections,
    log: SQLiteMessageLog,
) -> None:
    """CFS-A-WRITE-LARGER-THAN-ONE-STATEMENT-COMMITS-WHOLE."""

    # A Message row binds 13 values, so a limit of 20 leaves one Message per
    # statement.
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
        messages=messages,
        puts=tuple(_Note(key=f"a-{i}", value=i) for i in range(10)),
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
    assert await _keys(log) == {f"a-{i}" for i in range(10)}


@pytest.mark.anyio
async def test_each_command_path_read_crosses_once(
    log: SQLiteMessageLog,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """COT-THE-COMMAND-PATH-READS-CROSS-ONCE."""

    await _commit(
        log,
        command_id="seed",
        messages=(_message("seed-0", 0), _message("seed-1", 1)),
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
        await _keys(log)
        observed["read_rows"] = crossings.count

    assert receipt is not None
    assert high_water == LogPosition(2)
    assert observed == {
        "read_command_receipt": 1,
        "high_water": 1,
        "read_rows": 1,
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
