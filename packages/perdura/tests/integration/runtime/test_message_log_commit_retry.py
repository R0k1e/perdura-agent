"""Real-boundary coverage for `SQLiteMessageLog.commit_batch` retry behavior.

Retry lives entirely
inside `SQLiteMessageLog.commit_batch`
(`packages/perdura/src/perdura/infra/persistence/message_log/sqlite.py`): only
`sqlite3.OperationalError` is retried, at most three total attempts, with a
bounded jittered backoff, and a cancellation during backoff is never
swallowed into `MessageLogOperationFailed`.

Two failure-injection techniques are used, matching the plan's stated test
doubles:

- a real second `sqlite3` connection holding an `EXCLUSIVE` lock produces a
  genuine `sqlite3.OperationalError: database is locked` from the driver for
  the retryable scenarios (contended write, persistently locked store,
  cancellation during backoff);
- the existing `reject_actor_state_root` trigger technique (see
  `test_message_log_command_path.py::test_current_state_write_failure_rolls_back_message_batch`)
  produces a genuine `sqlite3.IntegrityError` for the durable-damage scenario,
  since SQLite trigger `RAISE(...)` outcomes are always
  `SQLITE_CONSTRAINT_TRIGGER` and can never surface as `OperationalError`; a
  narrow monkeypatch on the connection's `commit()` covers the two edge cases
  that need a `DatabaseError`/non-`DatabaseError` shape a real trigger cannot
  produce (a malformed disk image, and a non-`DatabaseError` driver failure).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import aiosqlite
import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.held_loop_clock import held_loop_clock
from helpers.instance_state import build_empty_instance_settings
from helpers.message_log import commit_messages
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from loguru import logger
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinition,
    CommandDefinitionRegistry,
    CommandFingerprint,
    FingerprintProjector,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
    ValidatedMessageDefinitionPublication,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    MessageDefinitionPublicationLoader,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import MessageLogOperationFailed
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict
from returns.result import Result, Success

_SLEEP_TARGET = "perdura.infra.persistence.message_log.sqlite.anyio.sleep"


class _CommandData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


class _MessageData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _fingerprint_data(data: BaseModel) -> BaseModel:
    return _CommandData.model_validate(data)


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    _CommandData.model_validate(data)
    InstanceState.model_validate(state)
    return True


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    validated = _CommandData.model_validate(data)
    InstanceState.model_validate(state)
    return (_message(f"message-{validated.value}", validated.value),)


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    validated_state = InstanceState.model_validate(state)
    _MessageData.model_validate(message.data)
    return validated_state


def _message(message_id: str, value: int) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("instance.recorded"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:backend"),
            ),
            at=OccurredAt(float(value)),
        ),
        data=_MessageData(value=value),
    )


def _command(command_id: str, value: int) -> Command:
    return Command(
        command_id=CommandId(command_id),
        name=CommandName("instance.record"),
        data=_CommandData(value=value),
    )


def _message_definitions() -> tuple[
    EffectiveMessageDefinitionRegistry,
    CommittedMessageDefinitionInstaller,
]:
    bootstrap = MessageDefinitionRegistry()
    bootstrap.register(
        MessageDefinition(
            name=parse_message_name("instance.recorded"),
            scope=MessageScope.INSTANCE,
            payload=_MessageData,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    bootstrap.close()
    return compose_effective_message_definition_registry(bootstrap)


class _UnexpectedPublicationLoader:
    async def load(
        self,
        message: Message,
        state: BaseModel,
    ) -> ValidatedMessageDefinitionPublication:
        del state
        raise AssertionError(
            "_UnexpectedPublicationLoader.load: core-only integration test "
            f"received a publication; message_id={message.meta.id!r}"
        )


def _publication_loader() -> MessageDefinitionPublicationLoader:
    return _UnexpectedPublicationLoader()


def _command_definitions() -> CommandDefinitionRegistry:
    registry = CommandDefinitionRegistry()
    registry.register(
        CommandDefinition(
            name=CommandName("instance.record"),
            actor_scope=ActorScope.INSTANCE,
            input_model=_CommandData,
            fingerprint_projector=FingerprintProjector(
                projection_model=_CommandData,
                covered_input_fields=("value",),
                project=_fingerprint_data,
            ),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(parse_message_name("instance.recorded"),),
        )
    )
    registry.close()
    return registry


class _RecordingObserver:
    def __init__(self) -> None:
        self.positions: list[LogPosition] = []

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        self.positions.append(through_position)
        return Success(None)


def _acquire_write_lock(path: Path) -> sqlite3.Connection:
    """Hold the SQLite RESERVED write lock from a genuine second connection.

    `BEGIN IMMEDIATE` (not `BEGIN EXCLUSIVE`) is deliberate: a RESERVED lock
    blocks another writer's own `BEGIN IMMEDIATE` -- the real contention this
    module reproduces -- while still permitting ordinary reads, so it does not
    also fault the unrelated `read_command_receipt` dedup check that
    `_process_domain_command` performs before `commit_batch` runs.
    """

    connection = sqlite3.connect(path, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    connection.execute("BEGIN IMMEDIATE")
    return connection


async def _open_log(
    path: Path,
) -> tuple[
    SQLiteMessageLog,
    EffectiveMessageDefinitionRegistry,
    CommittedMessageDefinitionInstaller,
]:
    message_definitions, publication_installer = _message_definitions()
    log = await SQLiteMessageLog.open(
        path,
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    return log, message_definitions, publication_installer


@pytest.mark.anyio
async def test_a_contended_write_replies_after_its_start_budget(
    log_connections,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    log, message_definitions, publication_installer = await _open_log(path)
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
            async with InstanceActor.running(
                message_log=log,
                commands=_command_definitions(),
                message_definitions=message_definitions,
                publication_loader=_publication_loader(),
                publication_installer=publication_installer,
                initial_state=InstanceState(
                    log_position=LogPosition(0),
                    settings=build_empty_instance_settings(),
                ),
                observer=observer,
                mailbox_capacity=2,
            ) as actor:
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
    assert any("commit_batch retrying" in record for record in log_records)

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
    log, message_definitions, publication_installer = await _open_log(path)
    await log_connections[log].execute("PRAGMA busy_timeout = 100")

    lock_connection = _acquire_write_lock(path)  # never released
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_SLEEP_TARGET, record_sleep)

    log_records: list[str] = []
    sink_id = logger.add(log_records.append)
    try:
        async with InstanceActor.running(
            message_log=log,
            commands=_command_definitions(),
            message_definitions=message_definitions,
            publication_loader=_publication_loader(),
            publication_installer=publication_installer,
            initial_state=InstanceState(
                log_position=LogPosition(0),
                settings=build_empty_instance_settings(),
            ),
            observer=_RecordingObserver(),
            mailbox_capacity=2,
        ) as actor:
            with pytest.raises(MessageLogOperationFailed, match="commit_batch"):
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
        "commit_batch retry exhausted" in record and "attempts=3" in record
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
    log, _message_defs, _installer = await _open_log(path)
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
            await commit_messages(
                log,
                command_id=CommandId("command-1"),
                command_fingerprint=CommandFingerprint("a" * 64),
                expected_position=LogPosition(0),
                messages=(_message("message-1", 1),),
            )
            outcome["error"] = AssertionError(
                "commit_messages returned normally; cancellation was swallowed"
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
    log, message_definitions, publication_installer = await _open_log(path)
    with sqlite_transaction(path) as connection:
        connection.execute(
            """
            CREATE TRIGGER reject_actor_state_root
            BEFORE UPDATE ON actor_state_root
            BEGIN
                SELECT RAISE(ABORT, 'injected actor state root failure');
            END
            """
        )

    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(_SLEEP_TARGET, record_sleep)

    async with InstanceActor.running(
        message_log=log,
        commands=_command_definitions(),
        message_definitions=message_definitions,
        publication_loader=_publication_loader(),
        publication_installer=publication_installer,
        initial_state=InstanceState(
            log_position=LogPosition(0),
            settings=build_empty_instance_settings(),
        ),
        observer=_RecordingObserver(),
        mailbox_capacity=2,
    ) as actor:
        with pytest.raises(MessageLogOperationFailed, match="commit_batch"):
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
    log, _message_defs, _installer = await _open_log(path)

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
        with pytest.raises(MessageLogOperationFailed, match="commit_batch"):
            await commit_messages(
                log,
                command_id=CommandId("command-1"),
                command_fingerprint=CommandFingerprint("a" * 64),
                expected_position=LogPosition(0),
                messages=(_message("message-1", 1),),
            )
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
    log, _message_defs, _installer = await _open_log(path)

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
            await commit_messages(
                log,
                command_id=CommandId("command-1"),
                command_fingerprint=CommandFingerprint("a" * 64),
                expected_position=LogPosition(0),
                messages=(_message("message-1", 1),),
            )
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
