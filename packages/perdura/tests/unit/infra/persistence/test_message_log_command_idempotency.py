from __future__ import annotations

import threading
from pathlib import Path

import aiosqlite
import anyio
import pytest
from anyio.to_thread import run_sync as run_sync_in_worker_thread
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.idempotency import message_id_forms, stored_message_id
from perdura.kernel.messaging.message_log import (
    CommandIdReuseDetected,
    ConcurrentWriterDetected,
    MessageLogOperationFailed,
)
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict

from packages.perdura.tests.helpers.message_log import commit_messages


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
            scope=MessageScope.INSTANCE,
            payload=_Payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    registry.close()
    resolver, _installer = compose_effective_message_definition_registry(registry)
    return resolver


def _message(message_id: str, value: int) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("test.recorded"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("instance-actor"),
            ),
            at=OccurredAt(float(value)),
        ),
        data=_Payload(value=value),
    )


@pytest.mark.anyio
async def test_same_command_id_and_fingerprint_returns_original_receipt(
    tmp_path: Path,
) -> None:
    log = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    original_messages = (_message("message-1", 1), _message("message-2", 2))
    original = await commit_messages(
        log,
        command_id=CommandId("command-1"),
        command_fingerprint=CommandFingerprint("a" * 64),
        expected_position=LogPosition(0),
        messages=original_messages,
    )

    repeated = await commit_messages(
        log,
        command_id=CommandId("command-1"),
        command_fingerprint=CommandFingerprint("a" * 64),
        expected_position=LogPosition(0),
        messages=(_message("ignored-message", 99),),
    )

    assert repeated == original
    assert await log.high_water() == LogPosition(2)
    committed = await log.read_command_receipt(CommandId("command-1"))
    assert committed is not None
    assert await log.read_after(LogPosition(0), limit=10) == (
        (LogPosition(1), SchemaVersion(1), original_messages[0]),
        (LogPosition(2), SchemaVersion(1), original_messages[1]),
    )
    await log.close()


@pytest.mark.anyio
async def test_reused_command_id_with_different_fingerprint_is_rejected(
    tmp_path: Path,
) -> None:
    log = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    await commit_messages(
        log,
        command_id=CommandId("command-1"),
        command_fingerprint=CommandFingerprint("a" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-1", 1),),
    )

    with pytest.raises(CommandIdReuseDetected):
        await commit_messages(
            log,
            command_id=CommandId("command-1"),
            command_fingerprint=CommandFingerprint("b" * 64),
            expected_position=LogPosition(1),
            messages=(_message("message-2", 2),),
        )

    assert await log.high_water() == LogPosition(1)
    await log.close()


@pytest.mark.anyio
async def test_stale_expected_position_rejects_the_entire_batch(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "domain.db"
    first = await SQLiteMessageLog.open(
        db_path,
        definitions=_registry(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    stale = await SQLiteMessageLog.open(
        db_path,
        definitions=_registry(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    captured_position = await stale.high_water()
    await commit_messages(
        first,
        command_id=CommandId("command-first"),
        command_fingerprint=CommandFingerprint("c" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-first", 1),),
    )

    with pytest.raises(ConcurrentWriterDetected):
        await commit_messages(
            stale,
            command_id=CommandId("command-stale"),
            command_fingerprint=CommandFingerprint("d" * 64),
            expected_position=captured_position,
            messages=(_message("message-stale", 2),),
        )

    assert await first.high_water() == LogPosition(1)
    assert await first.read_command_receipt(CommandId("command-stale")) is None
    await stale.close()
    await first.close()


async def _log_with_connection(
    path: Path,
) -> tuple[SQLiteMessageLog, aiosqlite.Connection]:
    definitions = _registry()
    owner_id = ActorStateOwnerId(str(LOCAL_INSTANCE_ID))
    initialized = await SQLiteMessageLog.open(
        path, definitions=definitions, scope=MessageScope.INSTANCE, owner_id=owner_id
    )
    await initialized.close()
    connection = await aiosqlite.connect(path)
    await connection.execute("PRAGMA foreign_keys = ON")
    return SQLiteMessageLog(
        path=path,
        connection=connection,
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=owner_id,
    ), connection


@pytest.mark.anyio
async def test_one_log_serializes_append_and_read_without_partial_batch(
    tmp_path: Path,
) -> None:
    log, connection = await _log_with_connection(tmp_path / "domain.db")
    first_insert_entered = threading.Event()
    release_first_insert = threading.Event()

    def block_first_insert(batch_index: int) -> int:
        if batch_index != 0:
            return batch_index
        first_insert_entered.set()
        if not release_first_insert.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise RuntimeError("test trigger timed out waiting to release first insert")
        return batch_index

    await connection.create_function("block_first_insert", 1, block_first_insert)
    await connection.execute(
        """
        CREATE TEMP TRIGGER block_message_log_first_insert
        AFTER INSERT ON message_log
        BEGIN
            SELECT block_first_insert(NEW.batch_index);
        END
        """
    )
    reader_started = anyio.Event()
    observed: list[tuple[tuple[LogPosition, SchemaVersion, Message], ...]] = []

    async def append_batch() -> None:
        await commit_messages(
            log,
            command_id=CommandId("command-concurrent"),
            command_fingerprint=CommandFingerprint("e" * 64),
            expected_position=LogPosition(0),
            messages=(
                _message("message-concurrent-1", 1),
                _message("message-concurrent-2", 2),
            ),
        )

    async def read_batch() -> None:
        reader_started.set()
        observed.append(await log.read_after(LogPosition(0), limit=10))

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(append_batch)
        entered = await run_sync_in_worker_thread(
            first_insert_entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert entered
        task_group.start_soon(read_batch)
        await reader_started.wait()
        release_first_insert.set()

    assert tuple(message.meta.id for _, _, message in observed[0]) == (
        MessageId("message-concurrent-1"),
        MessageId("message-concurrent-2"),
    )
    await log.close()


@pytest.mark.anyio
async def test_cancelled_append_rolls_back_before_connection_reuse(
    tmp_path: Path,
) -> None:
    log, connection = await _log_with_connection(tmp_path / "domain.db")
    insert_entered = threading.Event()
    release_insert = threading.Event()

    def block_insert(batch_index: int) -> int:
        insert_entered.set()
        if not release_insert.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise RuntimeError("test trigger timed out waiting to release insert")
        return batch_index

    await connection.create_function("block_insert", 1, block_insert)
    await connection.execute(
        """
        CREATE TEMP TRIGGER block_message_log_insert
        AFTER INSERT ON message_log
        BEGIN
            SELECT block_insert(NEW.batch_index);
        END
        """
    )
    cancel_scope_ready = anyio.Event()
    scopes: list[anyio.CancelScope] = []

    async def append_then_cancel() -> None:
        with anyio.CancelScope() as cancel_scope:
            scopes.append(cancel_scope)
            cancel_scope_ready.set()
            await commit_messages(
                log,
                command_id=CommandId("command-cancelled"),
                command_fingerprint=CommandFingerprint("f" * 64),
                expected_position=LogPosition(0),
                messages=(_message("message-cancelled", 1),),
            )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(append_then_cancel)
        await cancel_scope_ready.wait()
        entered = await run_sync_in_worker_thread(
            insert_entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert entered
        scopes[0].cancel()
        release_insert.set()

    await connection.execute("DROP TRIGGER block_message_log_insert")
    assert await log.high_water() == LogPosition(0)
    receipt = await commit_messages(
        log,
        command_id=CommandId("command-after-cancellation"),
        command_fingerprint=CommandFingerprint("1" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-after-cancellation", 2),),
    )
    assert receipt.first_position == LogPosition(1)
    await log.close()


@pytest.mark.anyio
async def test_insert_exception_rolls_back_partial_batch_before_connection_reuse(
    tmp_path: Path,
) -> None:
    log, connection = await _log_with_connection(tmp_path / "domain.db")

    def fail_second_insert(batch_index: int) -> int:
        if batch_index == 1:
            raise RuntimeError("injected second insert failure")
        return batch_index

    await connection.create_function("fail_second_insert", 1, fail_second_insert)
    await connection.execute(
        """
        CREATE TEMP TRIGGER fail_message_log_second_insert
        AFTER INSERT ON message_log
        BEGIN
            SELECT fail_second_insert(NEW.batch_index);
        END
        """
    )

    with pytest.raises(MessageLogOperationFailed, match="user-defined function"):
        await commit_messages(
            log,
            command_id=CommandId("command-failed"),
            command_fingerprint=CommandFingerprint("2" * 64),
            expected_position=LogPosition(0),
            messages=(
                _message("message-failed-1", 1),
                _message("message-failed-2", 2),
            ),
        )

    await connection.execute("DROP TRIGGER fail_message_log_second_insert")
    assert await log.high_water() == LogPosition(0)
    receipt = await commit_messages(
        log,
        command_id=CommandId("command-after-failure"),
        command_fingerprint=CommandFingerprint("3" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-after-failure", 3),),
    )
    assert receipt.first_position == LogPosition(1)
    await log.close()


@pytest.mark.anyio
async def test_a_command_recorded_in_the_long_form_is_the_same_command_when_retried_short(
    tmp_path: Path,
) -> None:
    command_id = CommandId(sha256_hex("a command recorded before the upgrade"))
    short_id, long_id = message_id_forms(command_id, 0)
    log = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId(str(LOCAL_INSTANCE_ID)),
    )
    original = await commit_messages(
        log,
        command_id=command_id,
        command_fingerprint=CommandFingerprint("a" * 64),
        expected_position=LogPosition(0),
        messages=(_message(str(long_id), 1),),
    )

    retried = await commit_messages(
        log,
        command_id=command_id,
        command_fingerprint=CommandFingerprint("a" * 64),
        expected_position=LogPosition(0),
        messages=(_message(str(short_id), 1),),
    )

    assert retried == original
    assert stored_message_id(command_id, retried.message_ids) == long_id
    assert await log.get(short_id) is None
    assert await log.high_water() == LogPosition(1)
