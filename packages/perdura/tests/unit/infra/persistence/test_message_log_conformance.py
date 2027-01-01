"""Public MessageLog contract tests against the production SQLite authority."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import anyio
import pytest
from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import JsonMigrationChain, JsonMigrationStep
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
from perdura.kernel.messaging.command import Command, CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    ConcurrentWriterDetected,
    MessageLogValidationFailed,
    MessageTimeKey,
)
from perdura.kernel.messaging.rows import RowStore, Transaction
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

CONFORMANCE_MESSAGE_NAME = "instance.recorded"


def _fingerprint(seed: str) -> CommandFingerprint:
    """Build a fingerprint the same shape every production producer emits."""

    return CommandFingerprint(hashlib.sha256(seed.encode("utf-8")).hexdigest())


class ConformanceData(BaseModel):
    """Closed payload registered for both implementations."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    ConformanceData.model_validate(message.data)
    return state


def _message(message_id: str, value: int) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name(CONFORMANCE_MESSAGE_NAME),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("recovered-conformance"),
            ),
            at=OccurredAt(float(value)),
        ),
        data=ConformanceData(value=value),
    )


class _NoInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


async def commit_messages(
    log: SQLiteMessageLog,
    *,
    command_id: CommandId,
    command_fingerprint: CommandFingerprint,
    expected_position: LogPosition,
    messages: tuple[Message, ...],
) -> AppendReceipt:
    """Commit Messages through one Command which changes no row."""

    def append(store: RowStore, position: LogPosition) -> Transaction:
        if position != expected_position:
            raise ConcurrentWriterDetected(
                expected_position=expected_position, actual_position=position
            )
        tx = Transaction(store, position)
        for message in messages:
            tx.append(message)
        return tx

    command = Command(
        command_id=command_id,
        name=CommandName("tests.commit_messages"),
        data=_NoInput(),
    )
    committed = await log.execute(command, command_fingerprint, append)
    return committed.receipt


@asynccontextmanager
async def _sqlite_log(root: Path) -> AsyncIterator[SQLiteMessageLog]:
    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=parse_message_name(CONFORMANCE_MESSAGE_NAME),
            scope=MessageScope.INSTANCE,
            payload=ConformanceData,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    registry.close()
    definitions = EffectiveMessageDefinitionRegistry(registry)
    log = await SQLiteMessageLog.open(
        root / "conformance.db",
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=LogOwnerId("local"),
    )
    try:
        yield log
    finally:
        await log.close()


OpenLog = Callable[[Path], AbstractAsyncContextManager[SQLiteMessageLog]]


@pytest.fixture
def open_log() -> OpenLog:
    """The sole production MessageLog implementation."""

    return _sqlite_log


async def _append(
    log: SQLiteMessageLog,
    *,
    command: str,
    fingerprint: CommandFingerprint,
    expected_position: int,
    messages: tuple[Message, ...],
) -> AppendReceipt:
    return await commit_messages(
        log,
        command_id=CommandId(command),
        command_fingerprint=fingerprint,
        expected_position=LogPosition(expected_position),
        messages=messages,
    )


async def test_append_allocates_consecutive_positions_from_the_high_water(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        assert await log.high_water() == LogPosition(0)

        receipt = await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1), _message("message-2", 2)),
        )

        assert receipt.first_position == LogPosition(1)
        assert receipt.last_position == LogPosition(2)
        assert receipt.message_ids == (MessageId("message-1"), MessageId("message-2"))
        assert await log.high_water() == LogPosition(2)


async def test_history_reads_return_the_committed_messages_in_order(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1), _message("message-2", 2)),
        )

        page = await log.read_after(LogPosition(0), limit=10)
        assert tuple(entry[0] for entry in page) == (LogPosition(1), LogPosition(2))
        assert tuple(entry[2].meta.id for entry in page) == (
            MessageId("message-1"),
            MessageId("message-2"),
        )

        located = await log.get(MessageId("message-2"))
        assert located is not None
        assert located[0] == LogPosition(2)
        assert await log.get(MessageId("absent")) is None


async def test_one_read_of_several_identities_answers_what_each_read_answers(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(
                _message("message-1", 1),
                _message("message-2", 2),
                _message("message-3", 3),
            ),
        )
        asked = (MessageId("message-3"), MessageId("absent"), MessageId("message-1"))

        located = await log.get_many(asked)

        one_by_one = {
            message_id: positioned
            for message_id in asked
            if (positioned := await log.get(message_id)) is not None
        }
        assert located == one_by_one
        assert set(located) == {MessageId("message-1"), MessageId("message-3")}
        assert await log.get_many(()) == {}


async def test_repeating_one_command_returns_the_original_receipt(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        first = await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1),),
        )

        repeated = await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1),),
        )

        assert repeated == first
        assert await log.high_water() == LogPosition(1)

        committed = await log.read_command_receipt(CommandId("command-1"))
        assert committed is not None
        assert committed.receipt == first
        assert committed.command_fingerprint == _fingerprint("fingerprint-1")


async def test_reusing_a_command_identity_with_another_payload_is_rejected(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1),),
        )

        with pytest.raises(CommandIdReuseDetected):
            await _append(
                log,
                command="command-1",
                fingerprint=_fingerprint("fingerprint-2"),
                expected_position=1,
                messages=(_message("message-2", 2),),
            )

        assert await log.high_water() == LogPosition(1)


async def test_a_stale_expected_position_rejects_the_whole_batch(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1),),
        )

        with pytest.raises(ConcurrentWriterDetected):
            await _append(
                log,
                command="command-2",
                fingerprint=_fingerprint("fingerprint-2"),
                expected_position=0,
                messages=(_message("message-2", 2), _message("message-3", 3)),
            )

        assert await log.high_water() == LogPosition(1)
        assert await log.get(MessageId("message-2")) is None
        assert await log.read_command_receipt(CommandId("command-2")) is None


async def test_reading_by_name_selects_only_matching_messages_after_a_cursor(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1), _message("message-2", 2)),
        )

        name = parse_message_name(CONFORMANCE_MESSAGE_NAME)
        assert tuple(
            entry[2].meta.id
            for entry in await log.read_by_name(name, after=LogPosition(0), limit=10)
        ) == (MessageId("message-1"), MessageId("message-2"))
        assert tuple(
            entry[2].meta.id
            for entry in await log.read_by_name(name, after=LogPosition(1), limit=10)
        ) == (MessageId("message-2"),)


async def test_reading_past_the_end_yields_nothing(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        await _append(
            log,
            command="command-1",
            fingerprint=_fingerprint("fingerprint-1"),
            expected_position=0,
            messages=(_message("message-1", 1),),
        )

        assert await log.read_after(LogPosition(1), limit=10) == ()
        assert await log.read_command_receipt(CommandId("absent")) is None


async def test_a_fingerprint_that_is_not_a_digest_is_rejected(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        with pytest.raises(MessageLogValidationFailed) as failure:
            await commit_messages(
                log,
                command_id=CommandId("command-1"),
                command_fingerprint=CommandFingerprint("fingerprint-1"),
                expected_position=LogPosition(0),
                messages=(_message("message-1", 1),),
            )

        assert failure.value.reason == "invalid_command_fingerprint"
        assert await log.high_water() == LogPosition(0)


async def test_a_non_positive_page_limit_is_rejected(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        with pytest.raises(MessageLogValidationFailed) as failure:
            await log.read_after(LogPosition(0), limit=0)

        assert failure.value.reason == "invalid_page_limit"


async def test_named_recorded_time_pages_remain_within_the_captured_high_water(
    open_log: OpenLog,
    tmp_path: Path,
) -> None:
    async with open_log(tmp_path) as log:
        await _append(
            log,
            command="recorded-time",
            fingerprint=_fingerprint("recorded-time"),
            expected_position=0,
            messages=tuple(
                _message(f"recorded-{index}", value)
                for index, value in enumerate((30, 10, 30, 20), 1)
            ),
        )
        high_water = await log.high_water()
        await _append(
            log,
            command="later-clock-rollback",
            fingerprint=_fingerprint("later-clock-rollback"),
            expected_position=4,
            messages=(_message("later", 5),),
        )
        name = parse_message_name(CONFORMANCE_MESSAGE_NAME)
        before: MessageTimeKey | None = None
        positions: list[LogPosition] = []
        while page := await log.read_named_before_time(
            name,
            high_water=high_water,
            before=before,
            limit=1,
        ):
            position, _version, message = page[-1]
            positions.append(position)
            before = MessageTimeKey(occurred_at=message.meta.at, sequence=position)
        assert positions == [
            LogPosition(3),
            LogPosition(1),
            LogPosition(4),
            LogPosition(2),
        ]
        bounded = await log.read_named_before_time(
            name,
            high_water=high_water,
            before=MessageTimeKey(
                occurred_at=OccurredAt(30.0), sequence=LogPosition(3)
            ),
            limit=10,
            not_before=OccurredAt(20.0),
        )
        assert [row[0] for row in bounded] == [LogPosition(1), LogPosition(4)]
        assert (
            await log.read_named_before_time(
                parse_message_name("instance.unrecorded"),
                high_water=high_water,
                before=None,
                limit=2,
            )
            == ()
        )


async def test_named_page_yields_during_decode_and_keeps_all_rows_in_order(
    tmp_path: Path,
) -> None:
    messages = tuple(_message(f"activity-{i}", i % 5) for i in range(257))
    async with _sqlite_log(tmp_path) as writer:
        receipt = await _append(
            writer,
            command="activity",
            fingerprint=_fingerprint("activity"),
            expected_position=0,
            messages=messages,
        )

    class ActivityData(ConformanceData):
        migrated: bool

    decode_started = anyio.Event()
    page_returned = anyio.Event()
    worker_ran_during_decode = False

    def migrate(payload: JsonObject) -> JsonObject:
        decode_started.set()
        return {**payload, "migrated": True}

    async def observe_decode(
        *, task_status: anyio.abc.TaskStatus[None] = anyio.TASK_STATUS_IGNORED
    ) -> None:
        nonlocal worker_ran_during_decode
        task_status.started()
        await decode_started.wait()
        worker_ran_during_decode = not page_returned.is_set()

    name = parse_message_name(CONFORMANCE_MESSAGE_NAME)
    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=name,
            scope=MessageScope.INSTANCE,
            payload=ActivityData,
            schema_version=SchemaVersion(2),
            reducer=_reduce,
            migration_chain=JsonMigrationChain(
                owner=str(name),
                version_field=None,
                baseline=SchemaVersion(1),
                current=SchemaVersion(2),
                steps=(
                    JsonMigrationStep(
                        from_version=SchemaVersion(1),
                        to_version=SchemaVersion(2),
                        removes=frozenset(),
                        introduces=frozenset({("migrated",)}),
                        migrate=migrate,
                    ),
                ),
            ),
        )
    )
    registry.close()
    definitions = EffectiveMessageDefinitionRegistry(registry)
    log = await SQLiteMessageLog.open(
        tmp_path / "conformance.db",
        definitions=definitions,
        scope=MessageScope.INSTANCE,
        owner_id=LogOwnerId("local"),
    )
    # Observe page decoding after the log has finished validating its history.
    decode_started = anyio.Event()
    try:
        async with anyio.create_task_group() as tasks:
            await tasks.start(observe_decode)
            page = await log.read_named_before_time(
                name, high_water=receipt.last_position, before=None, limit=257
            )
            page_returned.set()
    finally:
        await log.close()

    expected = tuple(
        (
            LogPosition(position),
            SchemaVersion(1),
            Message(
                meta=message.meta,
                data=ActivityData(value=int(message.meta.at), migrated=True),
            ),
        )
        for position, message in sorted(
            enumerate(messages, start=1),
            key=lambda entry: (entry[1].meta.at, entry[0]),
            reverse=True,
        )
    )
    assert page == expected
    assert worker_ran_during_decode


@pytest.mark.parametrize("limit", [0, -1])
async def test_named_recorded_time_read_refuses_nonpositive_limits(
    open_log: OpenLog,
    tmp_path: Path,
    limit: int,
) -> None:
    async with open_log(tmp_path) as log:
        with pytest.raises(MessageLogValidationFailed):
            await log.read_named_before_time(
                parse_message_name(CONFORMANCE_MESSAGE_NAME),
                high_water=LogPosition(0),
                before=None,
                limit=limit,
            )
