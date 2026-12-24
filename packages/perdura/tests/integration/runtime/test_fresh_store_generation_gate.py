from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

import aiosqlite
import anyio
import perdura.infra.persistence.message_log.sqlite as sqlite_adapter
import pytest
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.payload_bytes import encode_payload_bytes
from perdura.infra.persistence.message_log.schema import (
    INDEX_SQL,
    PERSISTENCE_FORMAT_ID,
    TABLE_SQL,
    validate_existing_store,
)
from perdura.infra.persistence.message_log.sqlite import (
    CURRENT_MESSAGE_LOG_GENERATION,
    SQLiteMessageLog,
)
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_initial_context_state,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.actor_current_state import (
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStateRecordValue,
)
from perdura.kernel.messaging.actor_state_partitions import (
    ActorStatePartition,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryNotClosedError,
    MessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import (
    LegacyRuntimeStateDetected,
    MessageLogDecodeFailed,
)
from perdura.kernel.messaging.rows import RowStore
from perdura.primitive.identities import ContextId, LogPosition, SchemaVersion
from pydantic import BaseModel, ConfigDict, RootModel


class _FrozenMetadataPayload(RootModel[JsonValue]):
    model_config = ConfigDict(frozen=True)


_METADATA_BEFORE_TITLE_SOURCE = _FrozenMetadataPayload.model_validate_json(
    '{"context_id":"test-context","parent_context_id":"root","layer":"workspace",'
    '"title":"Test Context","instructions":"Exercise the Context message store format",'
    '"lifecycle":"open","revision":0,"responsible_endpoint_id":null,'
    '"opened_message_id":null,"provisioning_message_id":null}'
)


@pytest.mark.anyio
async def test_incompatible_same_revision_metadata_is_refused_without_rewriting_old_bytes(
    tmp_path: Path,
) -> None:
    initial = _initial_context_plan()
    deltas = []
    for delta in initial.partition_deltas:
        if delta.partition is ActorStatePartition.CONTEXT_METADATA:
            record = delta.upserts[0]
            old_record = ActorStateRecordValue.capture(
                partition=record.partition,
                record_key=record.record_key,
                ordinal=record.ordinal,
                payload=_METADATA_BEFORE_TITLE_SOURCE,
            )
            deltas.append(delta.model_copy(update={"upserts": (old_record,)}))
        else:
            deltas.append(delta)
    old_plan = initial.model_copy(update={"partition_deltas": tuple(deltas)})
    path = tmp_path / "old-metadata.db"
    created = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=old_plan,
    )
    stored = await created.read_complete_state()
    await created.close()
    before = path.read_bytes()
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        recovered = await reopened.read_complete_state()
        assert recovered == stored
        with pytest.raises(ValueError, match="exact current shape"):
            assemble_context_state(recovered)
    finally:
        await reopened.close()
    assert path.read_bytes() == before


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _resolver() -> EffectiveMessageDefinitionRegistry:
    bootstrap = MessageDefinitionRegistry()
    bootstrap.register(
        MessageDefinition(
            name=parse_message_name("test.recorded"),
            scope=MessageScope.CONTEXT,
            payload=_Payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    bootstrap.close()
    resolver, _installer = compose_effective_message_definition_registry(bootstrap)
    return resolver


def _initial_context_state() -> ContextState:
    context_id = ContextId("test-context")
    return ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=ContextId("root"),
            layer=AgentRole.WORKSPACE,
            title="Test Context",
            instructions="Exercise the Context message store format",
        ),
    )


def _initial_context_plan() -> ActorStateInitialPlan:
    return plan_initial_context_state(_initial_context_state())


def _create_database(path: Path, statements: tuple[str, ...]) -> None:
    with sqlite_transaction(path) as connection:
        for statement in statements:
            connection.execute(statement)


@pytest.mark.anyio
async def test_unclosed_definition_registry_is_rejected_before_filesystem_touch(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "not-created" / "domain.db"
    unclosed = MessageDefinitionRegistry()

    with pytest.raises(DefinitionRegistryNotClosedError):
        compose_effective_message_definition_registry(unclosed)

    assert not db_path.parent.exists()


@pytest.mark.anyio
async def test_context_store_requires_provisioning_and_reopens_current_generation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "domain.db"
    with pytest.raises(ValueError, match="explicit provisioned initial state plan"):
        await SQLiteMessageLog.open(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )
    assert not db_path.exists()

    initialized = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_context_plan(),
    )
    before_restart = assemble_context_state(await initialized.read_complete_state())
    await initialized.close()

    with sqlite_transaction(db_path) as connection:
        generation = connection.execute("PRAGMA user_version").fetchone()
        format_id = connection.execute("PRAGMA application_id").fetchone()
    assert generation == (CURRENT_MESSAGE_LOG_GENERATION,)
    assert format_id == (PERSISTENCE_FORMAT_ID,)

    reopened = await SQLiteMessageLog.open(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        assert (
            assemble_context_state(await reopened.read_complete_state())
            == before_restart
        )
    finally:
        await reopened.close()


def test_current_revision_with_another_format_id_is_rejected_without_mutation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wrong-format.db"
    with sqlite_transaction(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE message_log (
                seq INTEGER PRIMARY KEY,
                command_id TEXT NOT NULL,
                command_name TEXT NOT NULL,
                command_fingerprint TEXT NOT NULL,
                batch_index INTEGER NOT NULL,
                batch_size INTEGER NOT NULL,
                message_id TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                source TEXT NOT NULL,
                occurred_at REAL NOT NULL,
                reply_to TEXT,
                caused_by TEXT,
                schema_version INTEGER NOT NULL,
                data_json TEXT NOT NULL
            );
            CREATE TABLE actor_state_root (
                singleton INTEGER PRIMARY KEY,
                scope TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                contract_version INTEGER NOT NULL,
                position INTEGER NOT NULL,
                root_sha256 TEXT NOT NULL
            );
            CREATE TABLE actor_state_partition (
                partition TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                record_count INTEGER NOT NULL,
                last_changed_position INTEGER NOT NULL
            );
            CREATE TABLE actor_state_record (
                partition TEXT NOT NULL,
                record_key TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                schema_version INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                last_changed_position INTEGER NOT NULL,
                PRIMARY KEY (partition, record_key)
            );
            """
        )
        connection.execute(f"PRAGMA user_version = {CURRENT_MESSAGE_LOG_GENERATION}")
        connection.execute("PRAGMA application_id = 0")
    before = db_path.read_bytes()

    with pytest.raises(LegacyRuntimeStateDetected, match="format_id_mismatch"):
        validate_existing_store(db_path)

    assert db_path.read_bytes() == before


@pytest.mark.anyio
@pytest.mark.parametrize("old_revision", (2, 3))
async def test_unowned_or_retired_store_is_refused_without_mutation(
    tmp_path: Path,
    old_revision: int,
) -> None:
    db_path = tmp_path / "old-format.db"
    with sqlite_transaction(db_path) as connection:
        connection.execute(TABLE_SQL)
        connection.execute("CREATE TABLE observer_cursor (observer TEXT PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE actor_state_snapshot (singleton INTEGER PRIMARY KEY)"
        )
        for statement in INDEX_SQL.values():
            connection.execute(statement)
        connection.execute(f"PRAGMA user_version = {old_revision}")
    bytes_before = db_path.read_bytes()

    with pytest.raises(LegacyRuntimeStateDetected) as captured:
        await SQLiteMessageLog.open(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )

    assert captured.value.actual_generation == old_revision
    assert captured.value.expected_generation == CURRENT_MESSAGE_LOG_GENERATION
    assert db_path.read_bytes() == bytes_before


@pytest.mark.anyio
async def test_exclusive_create_is_current_empty_and_never_overwrites(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "exclusive" / "domain.db"
    created = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_context_plan(),
    )
    assert await created.high_water() == LogPosition(0)
    await created.close()
    bytes_before = db_path.read_bytes()
    inode_before = db_path.stat().st_ino

    with pytest.raises(sqlite_adapter.MessageLogStoreAlreadyExists):
        await SQLiteMessageLog.create_exclusive(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
            initial_plan=_initial_context_plan(),
        )

    assert db_path.read_bytes() == bytes_before
    assert db_path.stat().st_ino == inode_before


@pytest.mark.anyio
async def test_concurrent_exclusive_create_has_one_owner(tmp_path: Path) -> None:
    db_path = tmp_path / "concurrent" / "domain.db"
    created_logs: list[SQLiteMessageLog] = []
    conflicts: list[sqlite_adapter.MessageLogStoreAlreadyExists] = []

    async def _create() -> None:
        try:
            created = await SQLiteMessageLog.create_exclusive(
                db_path,
                definitions=_resolver(),
                scope=MessageScope.CONTEXT,
                owner_id=ActorStateOwnerId("test-context"),
                initial_plan=_initial_context_plan(),
            )
        except sqlite_adapter.MessageLogStoreAlreadyExists as error:
            conflicts.append(error)
            return
        created_logs.append(created)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_create)
        tasks.start_soon(_create)

    assert len(created_logs) == 1
    assert len(conflicts) == 1
    assert await created_logs[0].high_water() == LogPosition(0)
    await created_logs[0].close()


@pytest.mark.anyio
async def test_concurrent_open_of_provisioned_store_returns_two_current_handles(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "concurrent-open" / "domain.db"
    initial = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_context_plan(),
    )
    await initial.close()
    opened_logs: list[SQLiteMessageLog] = []
    failures: list[BaseException] = []
    start = anyio.Event()

    async def _open() -> None:
        await start.wait()
        try:
            opened = await SQLiteMessageLog.open(
                db_path,
                definitions=_resolver(),
                scope=MessageScope.CONTEXT,
                owner_id=ActorStateOwnerId("test-context"),
            )
        except BaseException as error:
            failures.append(error)
            return
        opened_logs.append(opened)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_open)
        tasks.start_soon(_open)
        start.set()

    high_waters: list[LogPosition] = []
    for opened in opened_logs:
        high_waters.append(await opened.high_water())
    for opened in opened_logs:
        await opened.close()
    assert failures == []
    assert len(opened_logs) == 2
    assert high_waters == [LogPosition(0), LogPosition(0)]


@pytest.mark.anyio
async def test_exclusive_create_never_returns_a_replaced_final_inode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "replaced-after-initialize" / "domain.db"
    competitor_bytes = b"competitor-owned"
    real_initialize = sqlite_adapter.initialize_store

    async def _initialize_then_replace(
        connection: aiosqlite.Connection,
        *,
        owner_id: ActorStateOwnerId,
        plan: ActorStateInitialPlan | None,
        first_rows: Callable[[RowStore], object] | None,
        path: Path,
    ) -> None:
        await real_initialize(
            connection,
            owner_id=owner_id,
            plan=plan,
            first_rows=first_rows,
            path=path,
        )
        if db_path.exists():
            db_path.unlink()
        db_path.write_bytes(competitor_bytes)

    monkeypatch.setattr(
        sqlite_adapter,
        "initialize_store",
        _initialize_then_replace,
    )

    created: SQLiteMessageLog | None = None
    conflict: sqlite_adapter.MessageLogStoreAlreadyExists | None = None
    try:
        created = await SQLiteMessageLog.create_exclusive(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
            initial_plan=_initial_context_plan(),
        )
    except sqlite_adapter.MessageLogStoreAlreadyExists as error:
        conflict = error
    finally:
        if created is not None:
            await created.close()

    assert conflict is not None
    assert db_path.read_bytes() == competitor_bytes


@pytest.mark.anyio
async def test_cancelled_exclusive_initialization_removes_its_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "cancelled" / "domain.db"
    cancel_scope = anyio.CancelScope()

    async def _cancel_initialization(
        _connection: object,
        *,
        plan: ActorStateInitialPlan,
        path: Path,
    ) -> None:
        del plan, path
        cancel_scope.cancel()
        await anyio.sleep(0)

    monkeypatch.setattr(sqlite_adapter, "initialize_store", _cancel_initialization)

    with cancel_scope:
        await SQLiteMessageLog.create_exclusive(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
            initial_plan=_initial_context_plan(),
        )

    assert not db_path.exists()
    assert tuple(db_path.parent.iterdir()) == ()


@pytest.mark.anyio
async def test_failed_exclusive_cleanup_never_deletes_a_competing_inode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "replaced" / "domain.db"
    competitor_bytes = b"competitor-owned"

    async def _replace_then_fail(
        _connection: object,
        *,
        plan: ActorStateInitialPlan,
        path: Path,
    ) -> None:
        del plan, path
        if db_path.exists():
            db_path.unlink()
        db_path.write_bytes(competitor_bytes)
        raise RuntimeError("injected initialization failure")

    monkeypatch.setattr(sqlite_adapter, "initialize_store", _replace_then_fail)

    with pytest.raises(RuntimeError, match="injected initialization failure"):
        await SQLiteMessageLog.create_exclusive(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
            initial_plan=_initial_context_plan(),
        )

    assert db_path.read_bytes() == competitor_bytes
    assert tuple(db_path.parent.iterdir()) == (db_path,)


@pytest.mark.anyio
async def test_exclusive_reservation_metadata_runs_off_the_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_loop_thread = threading.get_ident()
    db_path = tmp_path / "threaded" / "domain.db"
    operation_threads: list[tuple[str, int]] = []
    real_mkdir = Path.mkdir
    real_open = os.open

    def _tracked_mkdir(
        path: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if path == db_path.parent:
            operation_threads.append(("mkdir", threading.get_ident()))
        real_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    def _tracked_open(
        path: str | bytes | Path,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        candidate = Path(path)
        if candidate.parent == db_path.parent and candidate.name.endswith(
            ".provisioning"
        ):
            operation_threads.append(("reserve", threading.get_ident()))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(Path, "mkdir", _tracked_mkdir)
    monkeypatch.setattr(os, "open", _tracked_open)

    created = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_context_plan(),
    )
    await created.close()

    assert {name for name, _thread_id in operation_threads} == {"mkdir", "reserve"}
    assert all(thread_id != event_loop_thread for _name, thread_id in operation_threads)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "statements",
    [
        ("CREATE TABLE context_state_snapshot (id TEXT PRIMARY KEY)",),
        ("PRAGMA user_version = 999",),
        (
            "CREATE TABLE context_state_snapshot (id TEXT PRIMARY KEY)",
            "CREATE TABLE message_log (seq INTEGER PRIMARY KEY)",
            f"PRAGMA user_version = {CURRENT_MESSAGE_LOG_GENERATION}",
        ),
    ],
    ids=("legacy", "unknown", "mixed"),
)
async def test_rejected_store_generation_is_byte_identical_after_failure(
    tmp_path: Path,
    statements: tuple[str, ...],
) -> None:
    db_path = tmp_path / "domain.db"
    _create_database(db_path, statements)
    bytes_before = db_path.read_bytes()
    entries_before = tuple(sorted(path.name for path in tmp_path.iterdir()))

    with pytest.raises(LegacyRuntimeStateDetected) as captured:
        await SQLiteMessageLog.open(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )

    assert captured.value.path == db_path
    assert captured.value.expected_generation == CURRENT_MESSAGE_LOG_GENERATION
    assert db_path.read_bytes() == bytes_before
    assert tuple(sorted(path.name for path in tmp_path.iterdir())) == entries_before


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("name", "schema_version", "data_json"),
    [
        ("unknown.recorded", 1, '{"value":1}'),
        ("test.recorded", 999, '{"value":1}'),
        ("test.recorded", 1, '{"unexpected":1}'),
    ],
    ids=("unknown-name", "unknown-version", "invalid-payload"),
)
async def test_current_generation_rejects_undecodable_history_during_open(
    tmp_path: Path,
    name: str,
    schema_version: int,
    data_json: str,
) -> None:
    db_path = tmp_path / "domain.db"
    initialized = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_resolver(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_context_plan(),
    )
    await initialized.close()
    with sqlite_transaction(db_path) as connection:
        connection.execute(
            """
            INSERT INTO message_log (
                seq, command_id, command_name, command_fingerprint,
                batch_index, batch_size,
                message_id, name, source, occurred_at, reply_to, caused_by,
                schema_version, data_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                "command-invalid",
                "tests.invalid",
                "a" * 64,
                0,
                1,
                "message-invalid",
                name,
                '{"kind":"runtime","component_id":"context-actor","content_authority":"runtime"}',
                1.0,
                None,
                None,
                schema_version,
                encode_payload_bytes(data_json),
            ),
        )
        connection.execute(
            "UPDATE actor_state_root SET position = 1 WHERE singleton = 1"
        )
    bytes_before = db_path.read_bytes()
    entries_before = tuple(sorted(path.name for path in tmp_path.iterdir()))

    with pytest.raises(MessageLogDecodeFailed) as captured:
        await SQLiteMessageLog.open(
            db_path,
            definitions=_resolver(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )

    error = captured.value
    assert isinstance(error, LegacyRuntimeStateDetected)
    assert error.path == db_path
    assert error.scope is MessageScope.CONTEXT
    assert error.position == 1
    assert error.message_id == "message-invalid"
    assert error.name == name
    assert error.actual_version == schema_version
    assert error.supported_versions == ((1,) if name == "test.recorded" else ())
    assert db_path.read_bytes() == bytes_before
    assert tuple(sorted(path.name for path in tmp_path.iterdir())) == entries_before


pytestmark = pytest.mark.contract_family("runtime.storage")
