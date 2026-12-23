from __future__ import annotations

from pathlib import Path

import pytest
from helpers.instance_state import build_empty_instance_settings
from helpers.sqlite_transaction import sqlite_transaction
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
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.kernel.actor.instance import InstanceActor
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.actor_state_partitions import INSTANCE_STATE_PARTITIONS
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
from perdura.kernel.messaging.message_log import (
    ConcurrentWriterDetected,
    MessageLogDecodeFailed,
    MessageLogOperationFailed,
)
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

from packages.perdura.tests.helpers.actor_deadline import actor_test_deadline
from packages.perdura.tests.helpers.message_log import commit_messages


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
            "_UnexpectedPublicationLoader.load: core-only integration test received "
            f"a publication; message_id={message.meta.id!r}"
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


@pytest.mark.anyio
async def test_backend_command_path_is_exactly_idempotent(tmp_path: Path) -> None:
    message_definitions, publication_installer = _message_definitions()
    log = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    observer = _RecordingObserver()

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
        assert await log.read_after(LogPosition(0), limit=10) == (
            (LogPosition(1), SchemaVersion(1), _message("message-1", 1)),
        )

    with sqlite_transaction(tmp_path / "domain.db") as connection:
        root = connection.execute(
            """
            SELECT scope, owner_id, position
            FROM actor_state_root
            WHERE singleton = 1
            """
        ).fetchone()
        descriptors = tuple(
            connection.execute(
                """
                SELECT partition, record_count, last_changed_position
                FROM actor_state_partition
                ORDER BY partition
                """
            ).fetchall()
        )
        records = tuple(
            connection.execute(
                """
                SELECT partition, record_key, last_changed_position
                FROM actor_state_record
                ORDER BY partition, record_key
                """
            ).fetchall()
        )

    assert root == ("instance", "local", 1)
    # A fresh Instance store seeds one descriptor per declared partition. Read
    # against the live catalog rather than a literal count: the count went stale
    # the moment a partition was added, and naming the partitions says what the
    # count only implies.
    assert tuple(row[0] for row in descriptors) == tuple(
        partition.value for partition in INSTANCE_STATE_PARTITIONS
    )
    assert {(row[0], row[1].split("\0")[0]) for row in records} == {
        ("instance.directory", "root"),
        ("instance.settings", "settings"),
        ("instance.settings", "setup"),
    }
    assert all(row[2] == 0 for row in descriptors)
    assert all(row[2] == 0 for row in records)


@pytest.mark.anyio
async def test_store_admission_rejects_command_history_without_definitions(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    original_definitions, original_installer = _message_definitions()
    original_log = await SQLiteMessageLog.open(
        path,
        definitions=original_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    async with InstanceActor.running(
        message_log=original_log,
        commands=_command_definitions(),
        message_definitions=original_definitions,
        publication_loader=_publication_loader(),
        publication_installer=original_installer,
        initial_state=InstanceState(
            log_position=LogPosition(0),
            settings=build_empty_instance_settings(),
        ),
        observer=_RecordingObserver(),
        mailbox_capacity=2,
    ) as actor:
        original_receipt = await actor.ref.ask(
            _command("command-1", 1),
            deadline=actor_test_deadline(),
        )

    del original_receipt
    empty = MessageDefinitionRegistry()
    empty.close()
    current_definitions, _installer = compose_effective_message_definition_registry(
        empty
    )
    with pytest.raises(MessageLogDecodeFailed, match=r"instance\.recorded"):
        await SQLiteMessageLog.open(
            path,
            definitions=current_definitions,
            scope=MessageScope.INSTANCE,
            owner_id=ActorStateOwnerId("local"),
        )


@pytest.mark.anyio
async def test_unchanged_state_records_are_not_rewritten_by_later_command(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    message_definitions, publication_installer = _message_definitions()
    log = await SQLiteMessageLog.open(
        path,
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )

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
        with sqlite_transaction(path) as connection:
            original_record_positions = tuple(
                connection.execute(
                    "SELECT partition, record_key, last_changed_position "
                    "FROM actor_state_record ORDER BY partition, record_key"
                ).fetchall()
            )
        assert original_record_positions
        assert all(
            position == 0 for _partition, _key, position in original_record_positions
        )
        await actor.ref.ask(_command("command-1", 1), deadline=actor_test_deadline())
        await actor.ref.ask(_command("command-2", 2), deadline=actor_test_deadline())

    with sqlite_transaction(path) as connection:
        root_position = connection.execute(
            "SELECT position FROM actor_state_root WHERE singleton = 1"
        ).fetchone()
        descriptor_positions = tuple(
            row[0]
            for row in connection.execute(
                """
                SELECT last_changed_position
                FROM actor_state_partition
                ORDER BY partition
                """
            ).fetchall()
        )
        record_positions = tuple(
            connection.execute(
                """
                SELECT partition, record_key, last_changed_position
                FROM actor_state_record
                ORDER BY partition, record_key
                """
            ).fetchall()
        )

    assert root_position == (2,)
    assert descriptor_positions == (0,) * len(INSTANCE_STATE_PARTITIONS)
    assert record_positions == original_record_positions


@pytest.mark.anyio
async def test_current_state_write_failure_rolls_back_message_batch(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    message_definitions, publication_installer = _message_definitions()
    log = await SQLiteMessageLog.open(
        path,
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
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
        with sqlite_transaction(path) as connection:
            original_record_positions = tuple(
                connection.execute(
                    "SELECT partition, record_key, last_changed_position "
                    "FROM actor_state_record ORDER BY partition, record_key"
                ).fetchall()
            )
        assert original_record_positions
        assert all(
            position == 0 for _partition, _key, position in original_record_positions
        )
        with pytest.raises(MessageLogOperationFailed, match="commit_batch"):
            await actor.ref.ask(
                _command("command-atomic", 1),
                deadline=actor_test_deadline(),
            )

    with sqlite_transaction(path) as connection:
        message_count = connection.execute(
            "SELECT COUNT(*) FROM message_log"
        ).fetchone()
        root = connection.execute(
            "SELECT position FROM actor_state_root WHERE singleton = 1"
        ).fetchone()
        descriptor_positions = tuple(
            row[0]
            for row in connection.execute(
                "SELECT last_changed_position FROM actor_state_partition"
            ).fetchall()
        )
        record_positions = tuple(
            connection.execute(
                "SELECT partition, record_key, last_changed_position "
                "FROM actor_state_record ORDER BY partition, record_key"
            ).fetchall()
        )
    assert message_count == (0,)
    assert root == (0,)
    assert descriptor_positions == (0,) * len(INSTANCE_STATE_PARTITIONS)
    assert record_positions == original_record_positions


@pytest.mark.anyio
async def test_stale_writer_faults_backend_without_retry_or_notification(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    message_definitions, publication_installer = _message_definitions()
    actor_log = await SQLiteMessageLog.open(
        path,
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    competing_log = await SQLiteMessageLog.open(
        path,
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    observer = _RecordingObserver()

    async with InstanceActor.running(
        message_log=actor_log,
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
        await commit_messages(
            competing_log,
            command_id=CommandId("command-competing"),
            command_fingerprint=CommandFingerprint("a" * 64),
            expected_position=LogPosition(0),
            messages=(_message("message-competing", 1),),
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
        assert await competing_log.high_water() == LogPosition(1)
        assert (
            await competing_log.read_command_receipt(CommandId("command-stale")) is None
        )

    await competing_log.close()


@pytest.mark.anyio
async def test_concrete_message_log_read_failure_faults_backend(
    tmp_path: Path,
) -> None:
    message_definitions, publication_installer = _message_definitions()
    log = await SQLiteMessageLog.open(
        tmp_path / "domain.db",
        definitions=message_definitions,
        scope=MessageScope.INSTANCE,
        owner_id=ActorStateOwnerId("local"),
    )
    with sqlite_transaction(tmp_path / "domain.db") as connection:
        connection.execute("DROP TABLE message_log")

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
        with pytest.raises(MessageLogOperationFailed, match="read_command_receipt"):
            await actor.ref.ask(
                _command("command-fault", 1), deadline=actor_test_deadline()
            )
        with pytest.raises(ActorFaultedError, match="InstanceActor"):
            await actor.ref.ask(
                _command("command-rejected", 2), deadline=actor_test_deadline()
            )


pytestmark = pytest.mark.contract_family("runtime.storage")
