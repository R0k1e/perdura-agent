"""A commit is retried only while the database is locked, and in bounded time.

Only `sqlite3.OperationalError` is retried, at most three times in all with a
bounded jittered backoff, and a cancellation during backoff is never swallowed
into `MessageLogOperationFailed`. A second `sqlite3` connection that holds the
write lock produces the genuine locked database. A trigger that raises produces
a genuine `sqlite3.IntegrityError`, which is durable damage. A replaced
`commit()` covers a malformed disk image and a driver failure that is no
`DatabaseError`, which no trigger can produce.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.held_loop_clock import held_loop_clock
from helpers.instance_actor import open_instance_log, running_instance
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from loguru import logger
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.log_advance_observer import ObserverPublishFailure
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.instance.definitions import INSTANCE_COMMANDS
from perdura.kernel.instance.rows import InstanceTransaction
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import MessageLogOperationFailed
from perdura.kernel.messaging.row_commands import execute_command
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
)
from returns.result import Result, Success

_SLEEP_TARGET = "perdura.infra.persistence.message_log.sqlite.anyio.sleep"


def _command(command_id: str, seed: int) -> Command:
    return Command(
        command_id=CommandId(command_id),
        name=CHANGE_INSTANCE_SETTINGS_NAME,
        data=ChangeInstanceSettings(
            patch=InstanceSettingsPatch(seed=seed),
            message_id=MessageId(f"message-{seed}"),
            occurred_at=OccurredAt(float(seed)),
            caused_by=None,
        ),
    )


class _RecordingObserver:
    def __init__(self) -> None:
        self.positions: list[LogPosition] = []

    def publish(
        self, through_position: LogPosition
    ) -> Result[None, ObserverPublishFailure]:
        self.positions.append(through_position)
        return Success(None)


def _refuse_facts(path: Path) -> None:
    """Make SQLite refuse the fact a Command appends after it wrote its rows."""

    with sqlite_transaction(path) as connection:
        connection.execute(
            """
            CREATE TRIGGER refuse_facts BEFORE INSERT ON message_log
            BEGIN SELECT RAISE(ABORT, 'injected append failure'); END
            """
        )


async def _commit(log: SQLiteMessageLog) -> None:
    await execute_command(
        log,
        INSTANCE_COMMANDS,
        _command("command-1", 1),
        lambda store, position, command: InstanceTransaction(
            store, position, command.data, verify_resource=lambda _record: True
        ),
    )


def _acquire_write_lock(path: Path) -> sqlite3.Connection:
    """Hold the SQLite RESERVED write lock from a genuine second connection.

    `BEGIN IMMEDIATE` (not `BEGIN EXCLUSIVE`) is deliberate: a RESERVED lock
    blocks another writer's own `BEGIN IMMEDIATE` -- the real contention this
    module reproduces -- while still permitting ordinary reads.
    """

    connection = sqlite3.connect(path, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    connection.execute("BEGIN IMMEDIATE")
    return connection


@pytest.mark.anyio
async def test_a_contended_write_replies_after_its_start_budget(
    log_connections,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    log = await open_instance_log(path)
    await log_connections[log].execute("PRAGMA busy_timeout = 200")

    lock_connection = _acquire_write_lock(path)
    waits: list[float] = []

    log_records: list[str] = []
    sink_id = logger.add(log_records.append)
    observer = _RecordingObserver()
    try:
        with held_loop_clock() as clock:

            async def release_lock_and_record(seconds: float) -> None:
                waits.append(seconds)
                clock.advance(20)
                await anyio.lowlevel.checkpoint()
                await anyio.lowlevel.checkpoint()
                lock_connection.commit()

            monkeypatch.setattr(_SLEEP_TARGET, release_lock_and_record)
            async with running_instance(log, observer=observer) as actor:
                first_receipt = await actor.ref.ask(
                    _command("command-1", 1), deadline=LocalDeadline(clock() + 10)
                )
                # forbidden: "the Actor mailbox is not faulted" / "the Job is not
                # taken out of service" -- proven by a second command succeeding.
                second_receipt = await actor.ref.ask(
                    _command("command-2", 2), deadline=actor_test_deadline()
                )
                assert actor.state.log_position == LogPosition(2)
    finally:
        logger.remove(sink_id)
        lock_connection.close()

    # exactly one retry: attempt 1 failed, attempt 2 succeeded.
    assert len(waits) == 1
    assert first_receipt.first_position == LogPosition(1)
    assert first_receipt.last_position == LogPosition(1)
    assert second_receipt.first_position == LogPosition(2)
    assert observer.positions == [LogPosition(1), LogPosition(2)]
    assert any("commit retrying" in record for record in log_records)

    with sqlite_transaction(path) as connection:
        message_count = connection.execute(
            "SELECT COUNT(*) FROM message_log"
        ).fetchone()[0]
        message_ids = tuple(
            row[0]
            for row in connection.execute(
                "SELECT message_id FROM message_log ORDER BY seq"
            ).fetchall()
        )
    # no fact is written twice, no gap: exactly the facts one successful
    # commit per Command would produce, in one contiguous position range.
    assert message_count == 2
    assert message_ids == ("message-1", "message-2")


@pytest.mark.anyio
async def test_a_persistently_locked_store_gives_up_in_bounded_time(
    log_connections,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    log = await open_instance_log(path)
    await log_connections[log].execute("PRAGMA busy_timeout = 100")

    lock_connection = _acquire_write_lock(path)  # never released
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_SLEEP_TARGET, record_sleep)

    log_records: list[str] = []
    sink_id = logger.add(log_records.append)
    try:
        async with running_instance(log, observer=_RecordingObserver()) as actor:
            with pytest.raises(
                MessageLogOperationFailed, match=r"SQLiteMessageLog\.execute"
            ):
                await actor.ref.ask(
                    _command("command-1", 1), deadline=actor_test_deadline()
                )
            # the caller's existing fault handling runs unchanged: the Actor
            # is faulted exactly as it is today on any MessageLogError.
            with pytest.raises(ActorFaultedError, match="InstanceActor"):
                await actor.ref.ask(
                    _command("command-2", 2), deadline=actor_test_deadline()
                )
    finally:
        logger.remove(sink_id)
        lock_connection.close()

    # exactly 3 attempts: 2 backoffs between them, then exhaustion.
    assert len(waits) == 2
    assert any(
        "commit retry exhausted" in record and "attempts=3" in record
        for record in log_records
    )

    with sqlite_transaction(path) as connection:
        message_count = connection.execute(
            "SELECT COUNT(*) FROM message_log"
        ).fetchone()
    assert message_count == (0,)


@pytest.mark.anyio
async def test_cancellation_during_backoff_is_not_swallowed(
    log_connections,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    log = await open_instance_log(path)
    await log_connections[log].execute("PRAGMA busy_timeout = 100")

    lock_connection = _acquire_write_lock(path)
    sleep_calls = 0
    entered_backoff = anyio.Event()
    outcome: dict[str, BaseException] = {}

    async def hang_until_cancelled(seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        entered_backoff.set()
        # `anyio.sleep` itself is patched to this function (it is the same
        # module object `sqlite.py` imports), so `sleep_forever` -- a
        # different attribute -- is used to wait instead of calling
        # `anyio.sleep` again. The surrounding task group cancels this from
        # the outside once it has observed the retry actually enter backoff.
        await anyio.sleep_forever()

    monkeypatch.setattr(_SLEEP_TARGET, hang_until_cancelled)

    async def run_commit() -> None:
        try:
            await _commit(log)
            outcome["error"] = AssertionError(
                "the commit returned normally; cancellation was swallowed"
            )
        except BaseException as error:  # capturing for assertion below
            outcome["error"] = error
            raise

    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(run_commit)
                await entered_backoff.wait()
                task_group.cancel_scope.cancel()
    finally:
        lock_connection.close()
        await log.close()

    captured = outcome["error"]
    assert not isinstance(captured, MessageLogOperationFailed), (
        "cancellation during backoff was replaced by MessageLogOperationFailed"
    )
    assert isinstance(captured, anyio.get_cancelled_exc_class())

    # abandoned without a further attempt: exactly one backoff was entered.
    assert sleep_calls == 1
    with sqlite_transaction(path) as connection:
        message_count = connection.execute(
            "SELECT COUNT(*) FROM message_log"
        ).fetchone()
    assert message_count == (0,)


@pytest.mark.anyio
async def test_durable_damage_is_not_retried(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    log = await open_instance_log(path)
    _refuse_facts(path)

    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_SLEEP_TARGET, record_sleep)

    async with running_instance(log, observer=_RecordingObserver()) as actor:
        with pytest.raises(
            MessageLogOperationFailed, match=r"SQLiteMessageLog\.execute"
        ):
            await actor.ref.ask(
                _command("command-atomic", 1), deadline=actor_test_deadline()
            )
        with pytest.raises(ActorFaultedError, match="InstanceActor"):
            await actor.ref.ask(
                _command("command-late", 2), deadline=actor_test_deadline()
            )

    # no backoff is taken and no second attempt is made.
    assert waits == []

    with sqlite_transaction(path) as connection:
        message_count = connection.execute(
            "SELECT COUNT(*) FROM message_log"
        ).fetchone()
    assert message_count == (0,)


@pytest.mark.anyio
async def test_malformed_disk_image_is_not_retried(
    log_connections,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge case of durable_damage_is_not_retried: a corrupt-image DatabaseError."""

    path = tmp_path / "domain.db"
    log = await open_instance_log(path)

    call_count = 0

    async def failing_commit() -> None:
        nonlocal call_count
        call_count += 1
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(log_connections[log], "commit", failing_commit)
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_SLEEP_TARGET, record_sleep)

    try:
        with pytest.raises(
            MessageLogOperationFailed, match=r"SQLiteMessageLog\.execute"
        ):
            await _commit(log)
    finally:
        monkeypatch.undo()
        await log.close()

    assert call_count == 1
    assert waits == []


@pytest.mark.anyio
async def test_non_database_driver_error_is_not_translated_or_retried(
    log_connections,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge case of durable_damage_is_not_retried: a non-DatabaseError driver error."""

    path = tmp_path / "domain.db"
    log = await open_instance_log(path)

    call_count = 0

    async def failing_commit() -> None:
        nonlocal call_count
        call_count += 1
        # sqlite3.InterfaceError is a real driver exception that is NOT a
        # DatabaseError (it is a sibling under sqlite3.Error), so it must
        # neither be translated into MessageLogOperationFailed nor retried.
        raise sqlite3.InterfaceError("interface misuse")

    monkeypatch.setattr(log_connections[log], "commit", failing_commit)
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_SLEEP_TARGET, record_sleep)

    try:
        with pytest.raises(sqlite3.InterfaceError):
            await _commit(log)
    finally:
        monkeypatch.undo()
        await log.close()

    assert call_count == 1
    assert waits == []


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
