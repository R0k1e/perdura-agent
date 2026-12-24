"""An Instance Command crosses one write transaction, once."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.instance_actor import open_instance_log, running_instance
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.notice.message_definition import MessageScope
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import (
    ConcurrentWriterDetected,
    MessageLogDecodeFailed,
    MessageLogOperationFailed,
)
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
)
from returns.result import Result, Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]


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


def _stored(path: Path) -> tuple[tuple[object, ...], ...]:
    with sqlite_transaction(path) as connection:
        return (
            *connection.execute("SELECT kind, key, body, changed FROM object"),
            *connection.execute("SELECT seq, message_id FROM message_log"),
        )


async def test_a_retried_command_returns_its_receipt_and_commits_once(
    tmp_path: Path,
) -> None:
    log = await open_instance_log(tmp_path / "domain.db")
    observer = _RecordingObserver()

    async with running_instance(log, observer=observer) as actor:
        first = await actor.ref.ask(
            _command("command-1", 1), deadline=actor_test_deadline()
        )
        repeated = await actor.ref.ask(
            _command("command-1", 1), deadline=actor_test_deadline()
        )

        assert repeated == first
        assert actor.state.log_position == LogPosition(1)
        assert observer.positions == [LogPosition(1)]
        assert await log.high_water() == LogPosition(1)
        committed = await log.read_command_receipt(CommandId("command-1"))
        assert committed is not None
        assert committed.receipt == first
        (fact,) = await log.read_after(LogPosition(0), limit=10)
        assert (fact[0], fact[2].meta.id) == (LogPosition(1), MessageId("message-1"))


async def test_store_admission_rejects_command_history_without_definitions(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        await actor.ref.ask(_command("command-1", 1), deadline=actor_test_deadline())

    empty = MessageDefinitionRegistry()
    empty.close()
    definitions, _installer = compose_effective_message_definition_registry(empty)
    with pytest.raises(MessageLogDecodeFailed, match=r"instance\.settings_changed"):
        await SQLiteMessageLog.open(
            path,
            definitions=definitions,
            scope=MessageScope.INSTANCE,
            owner_id=ActorStateOwnerId("local"),
        )


async def test_a_refused_append_rolls_back_the_rows_written_before_it(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        await actor.ref.ask(_command("command-1", 1), deadline=actor_test_deadline())
        _refuse_facts(path)
        before = _stored(path)
        with pytest.raises(MessageLogOperationFailed, match="commit_batch"):
            await actor.ref.ask(
                _command("command-atomic", 2), deadline=actor_test_deadline()
            )

    assert before
    assert _stored(path) == before


async def test_stale_writer_faults_backend_without_retry_or_notification(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    observer = _RecordingObserver()

    async with running_instance(path, observer=observer) as actor:
        async with running_instance(path) as competing:
            await competing.ref.ask(
                _command("command-competing", 1), deadline=actor_test_deadline()
            )

        with pytest.raises(ConcurrentWriterDetected):
            await actor.ref.ask(
                _command("command-stale", 2), deadline=actor_test_deadline()
            )
        with pytest.raises(ActorFaultedError, match="InstanceActor"):
            await actor.ref.ask(
                _command("command-late", 3), deadline=actor_test_deadline()
            )

        assert actor.state.log_position == LogPosition(0)
        assert observer.positions == []

    log = await open_instance_log(path)
    try:
        assert await log.high_water() == LogPosition(1)
        assert await log.read_command_receipt(CommandId("command-stale")) is None
    finally:
        await log.close()


async def test_a_store_that_cannot_be_read_faults_the_backend(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    async with running_instance(path) as actor:
        with sqlite_transaction(path) as connection:
            connection.execute("DROP TABLE message_log")
        with pytest.raises(MessageLogOperationFailed):
            await actor.ref.ask(
                _command("command-fault", 1), deadline=actor_test_deadline()
            )
        with pytest.raises(ActorFaultedError, match="InstanceActor"):
            await actor.ref.ask(
                _command("command-rejected", 2), deadline=actor_test_deadline()
            )
