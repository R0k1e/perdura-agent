from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import aiosqlite
import anyio
import anyio.to_thread
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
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
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log import sqlite as sqlite_module
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import plan_initial_context_state
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging import message_log as message_log_contract
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateCommitPlan,
    ActorStateInitialPlan,
    ActorStateOwnerId,
)
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import (
    LegacyRuntimeStateDetected,
    MessageLogClosed,
    MessageLogDecodeFailed,
    MessageLogOperationFailed,
    MessageLogValidationFailed,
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

from packages.perdura.tests.helpers.message_log import commit_messages


@pytest.fixture
def sqlite_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[Path, aiosqlite.Connection]:
    connections: dict[Path, aiosqlite.Connection] = {}
    connect = aiosqlite.connect

    def recording_connect(
        database: str | Path, **kwargs: object
    ) -> aiosqlite.Connection:
        connection = connect(database, **kwargs)
        connections[Path(database).resolve()] = connection
        return connection

    monkeypatch.setattr(aiosqlite, "connect", recording_connect)
    return connections


def _initial_plan() -> ActorStateInitialPlan:
    context_id = ContextId("test-context")
    return plan_initial_context_state(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Storage matrix",
                instructions="Exercise the message log",
            ),
        )
    )


class _PayloadV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str


class _PayloadV2(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    priority: int


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    count: int = 0


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    current = _State.model_validate(state)
    _PayloadV2.model_validate(message.data)
    return _State(count=current.count + 1)


def _registry() -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    registry.register(
        MessageDefinition(
            name=parse_message_name("task.created"),
            scope=MessageScope.CONTEXT,
            payload=_PayloadV2,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
    )
    registry.close()
    resolver, _installer = compose_effective_message_definition_registry(registry)
    return resolver


def _message(
    message_id: str,
    *,
    title: str = "write tests",
    priority: int = 3,
    reply_to: str | None = None,
    caused_by: str | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("task.created"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("job-actor"),
            ),
            at=OccurredAt(42.5),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
            caused_by=MessageId(caused_by) if caused_by is not None else None,
        ),
        data=_PayloadV2(title=title, priority=priority),
    )


@pytest.mark.anyio
async def test_fresh_store_appends_and_reads_canonical_messages(tmp_path: Path) -> None:
    db_path = tmp_path / "domain.db"
    log = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    messages = (
        _message("message-1", title="compressible café " * 128),
        _message("message-2", title="ship"),
    )

    receipt = await commit_messages(
        log,
        command_id=CommandId("command-1"),
        command_fingerprint=CommandFingerprint("a" * 64),
        expected_position=LogPosition(0),
        messages=messages,
    )

    assert receipt.first_position == LogPosition(1)
    assert receipt.last_position == LogPosition(2)
    assert receipt.message_ids == (MessageId("message-1"), MessageId("message-2"))
    assert await log.high_water() == LogPosition(2)
    assert await log.get(MessageId("message-1")) == (
        LogPosition(1),
        SchemaVersion(1),
        messages[0],
    )
    assert await log.read_after(LogPosition(0), limit=10) == (
        (LogPosition(1), SchemaVersion(1), messages[0]),
        (LogPosition(2), SchemaVersion(1), messages[1]),
    )
    assert await log.read_by_name(
        parse_message_name("task.created"),
        after=LogPosition(1),
        limit=10,
    ) == ((LogPosition(2), SchemaVersion(1), messages[1]),)
    assert await log.get_many(receipt.message_ids) == {
        message.meta.id: (LogPosition(index), SchemaVersion(1), message)
        for index, message in enumerate(messages, 1)
    }
    assert await log.read_named_before_time(
        messages[0].meta.name, high_water=receipt.last_position, before=None, limit=2
    ) == tuple(
        (LogPosition(index), SchemaVersion(1), messages[index - 1]) for index in (2, 1)
    )
    history = await log.read_history(after=LogPosition(0), limit=2)
    assert tuple(record.data for record in history.records) == tuple(
        message.data.model_dump(mode="json") for message in messages
    )

    committed = await log.read_command_receipt(CommandId("command-1"))
    assert committed is not None
    assert committed.command_fingerprint == CommandFingerprint("a" * 64)
    assert committed.receipt == receipt
    await log.close()

    with sqlite_transaction(db_path) as connection:
        versions = connection.execute(
            "SELECT schema_version, substr(data_json, 1, 1), length(data_json) "
            "FROM message_log ORDER BY seq"
        ).fetchall()
    assert [(version, tag) for version, tag, _ in versions] == [
        (1, b"\x01"),
        (1, b"\x00"),
    ]
    assert versions[0][2] < len(messages[0].data.model_dump_json().encode()) // 2


@pytest.mark.anyio
async def test_open_configures_wal_journal_mode_and_normal_synchronous(
    tmp_path: Path,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    """domain.db must use the same durability tradeoff as the runtime diagnostics database.

    The diagnostics store already sets `journal_mode=WAL` and
    `synchronous=NORMAL`; the Job MessageLog authority is the
    write path a recorded syscall commits through several times per call, so
    it must not be left on SQLite's default rollback-journal/FULL pairing,
    which fsyncs twice per commit.
    """

    db_path = tmp_path / "domain.db"
    log = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    try:
        journal_mode_row = await (
            await sqlite_connections[log.path.resolve()].execute("PRAGMA journal_mode")
        ).fetchone()
        synchronous_row = await (
            await sqlite_connections[log.path.resolve()].execute("PRAGMA synchronous")
        ).fetchone()
    finally:
        await log.close()

    assert journal_mode_row is not None
    assert journal_mode_row[0] == "wal"
    assert synchronous_row is not None
    assert synchronous_row[0] == 1  # PRAGMA synchronous=NORMAL


@pytest.mark.anyio
async def test_open_upgrades_a_pre_wal_store_to_wal_journal_mode(
    tmp_path: Path,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    """Reopening an existing non-WAL domain.db must switch it to WAL.

    A domain.db created before this change (or by any tool that leaves the
    default rollback journal in place) must not be stuck off WAL forever:
    `SQLiteMessageLog.open` on an existing store must switch it over, and
    doing so must be safe -- SQLite supports changing journal mode on an
    existing single-connection database at runtime.
    """

    db_path = tmp_path / "domain.db"
    created = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await created.close()

    with sqlite_transaction(db_path) as connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        pre_reopen_mode = connection.execute("PRAGMA journal_mode").fetchone()
    assert pre_reopen_mode is not None
    assert pre_reopen_mode[0] == "delete"

    reopened = await SQLiteMessageLog.open(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        journal_mode_row = await (
            await sqlite_connections[reopened.path.resolve()].execute(
                "PRAGMA journal_mode"
            )
        ).fetchone()
    finally:
        await reopened.close()

    assert journal_mode_row is not None
    assert journal_mode_row[0] == "wal"


@pytest.mark.anyio
async def test_create_exclusive_leaves_no_reservation_sidecar_residue(
    tmp_path: Path,
) -> None:
    """`create_exclusive`'s temp reservation must not leak a WAL sidecar.

    The reservation file (`tempfile.mkstemp`, a hidden dotfile) is opened in
    WAL mode by this change, hard-linked to `domain.db`, and then unlinked by
    its own bare name; a WAL connection's `-wal`/`-shm` sidecar is named
    after the exact path string it was opened with, not the file's inode, so
    the reservation's own sidecar is never carried by the hard link and must
    be removed explicitly or it is orphaned forever under a name no store
    validator recognises (wal-sidecar-orphaned-by-reservation-publish).
    """

    db_path = tmp_path / "domain.db"
    log = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    try:
        entries = {entry.name for entry in tmp_path.iterdir()}
    finally:
        await log.close()

    assert entries == {"domain.db", "domain.db-wal", "domain.db-shm"}


@pytest.mark.anyio
async def test_read_only_open_does_not_create_a_missing_store(tmp_path: Path) -> None:
    db_path = tmp_path / "missing" / "domain.db"

    with pytest.raises(LegacyRuntimeStateDetected):
        await SQLiteMessageLog.open_read_only(
            db_path,
            definitions=_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )

    assert not db_path.parent.exists()


@pytest.mark.anyio
async def test_read_only_snapshot_rejects_canonical_commit_without_mutation(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "domain.db"
    writer = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await writer.close()
    bytes_before = db_path.read_bytes()
    reader = await SQLiteMessageLog.open_read_only(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        with pytest.raises(MessageLogOperationFailed):
            await commit_messages(
                reader,
                command_id=CommandId("read-only-command"),
                command_fingerprint=CommandFingerprint("a" * 64),
                expected_position=LogPosition(0),
                messages=(_message("read-only-message"),),
            )
    finally:
        await reader.close()

    assert db_path.read_bytes() == bytes_before


@pytest.mark.anyio
async def test_store_admission_requires_current_domain_definitions(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "domain.db"
    writer = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await commit_messages(
        writer,
        command_id=CommandId("command-1"),
        command_fingerprint=CommandFingerprint("a" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-1"),),
    )
    await writer.close()
    empty = MessageDefinitionRegistry()
    empty.close()
    definitions, _installer = compose_effective_message_definition_registry(empty)
    with pytest.raises(MessageLogDecodeFailed, match=r"task\.created"):
        await SQLiteMessageLog.open(
            db_path,
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )


@pytest.mark.anyio
async def test_raw_history_page_cursor_advances_without_overlap(
    tmp_path: Path,
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await commit_messages(
        log,
        command_id=CommandId("command-page"),
        command_fingerprint=CommandFingerprint("b" * 64),
        expected_position=LogPosition(0),
        messages=(
            _message("message-1"),
            _message("message-2"),
            _message("message-3"),
        ),
    )

    first = await log.read_history(after=LogPosition(0), limit=2)
    second = await log.read_history(
        after=first.next_after_position or LogPosition(0),
        limit=2,
    )

    assert tuple(record.position for record in first.records) == (
        LogPosition(1),
        LogPosition(2),
    )
    assert first.next_after_position == LogPosition(2)
    assert tuple(record.position for record in second.records) == (LogPosition(3),)
    assert second.next_after_position is None
    await log.close()


@pytest.mark.anyio
async def test_commit_rejects_invalid_payload_without_partial_rows(
    tmp_path: Path,
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )

    invalid = _message("message-invalid").model_copy(
        update={"data": _PayloadV1(title="old payload")}
    )
    with pytest.raises(MessageLogValidationFailed) as invalid_error:
        await commit_messages(
            log,
            command_id=CommandId("command-invalid"),
            command_fingerprint=CommandFingerprint("c" * 64),
            expected_position=LogPosition(0),
            messages=(invalid,),
        )
    assert invalid_error.value.reason == "invalid_message_definition_or_payload"

    assert await log.high_water() == LogPosition(0)
    assert await log.read_command_receipt(CommandId("command-invalid")) is None
    await log.close()


@pytest.mark.anyio
async def test_a_value_over_the_stored_bound_is_refused_by_a_fact_that_names_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STEP-OUTPUT-007 (a-step-output-is-stored-once).

    SQLite's own refusal above SQLITE_LIMIT_LENGTH reads "string or blob too
    big" and names no record, no field and no store, and perdura relays that
    text verbatim because it has no raise site of its own for it. A run that
    reached the ceiling was diagnosable only by opening the multi-gigabyte
    store it had produced. The bound below the ceiling refuses first, and its
    context says which record and which field grew.
    """

    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )

    with pytest.raises(MessageLogValidationFailed) as captured:
        await commit_messages(
            log,
            command_id=CommandId("command-oversized"),
            command_fingerprint=CommandFingerprint("9" * 64),
            expected_position=LogPosition(0),
            messages=(
                _message("message-oversized", title="x" * (64 * 1024 * 1024 + 1)),
            ),
        )

    assert captured.value.reason == "stored_value_too_large"
    named = captured.value.context
    assert "message_log.data_json" in named
    assert "message-oversized" in named

    assert await log.high_water() == LogPosition(0)
    assert await log.get(MessageId("message-oversized")) is None
    await log.close()


@pytest.mark.anyio
async def test_existing_message_identity_rejects_whole_batch_before_insert(
    tmp_path: Path,
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await commit_messages(
        log,
        command_id=CommandId("command-first"),
        command_fingerprint=CommandFingerprint("d" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-existing"),),
    )

    with pytest.raises(MessageLogValidationFailed) as captured:
        await commit_messages(
            log,
            command_id=CommandId("command-conflict"),
            command_fingerprint=CommandFingerprint("e" * 64),
            expected_position=LogPosition(1),
            messages=(
                _message("message-must-not-commit"),
                _message("message-existing"),
            ),
        )
    assert captured.value.reason == "message_id_already_committed"

    assert await log.high_water() == LogPosition(1)
    assert await log.get(MessageId("message-must-not-commit")) is None
    await log.close()


@pytest.mark.anyio
async def test_reply_and_causal_parents_accept_only_prior_messages(
    tmp_path: Path,
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await commit_messages(
        log,
        command_id=CommandId("command-parent"),
        command_fingerprint=CommandFingerprint("f" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-parent"),),
    )

    accepted = await commit_messages(
        log,
        command_id=CommandId("command-related"),
        command_fingerprint=CommandFingerprint("1" * 64),
        expected_position=LogPosition(1),
        messages=(
            _message("message-earlier", reply_to="message-parent"),
            _message(
                "message-later",
                reply_to="message-earlier",
                caused_by="message-parent",
            ),
        ),
    )

    assert accepted.first_position == LogPosition(2)
    assert accepted.last_position == LogPosition(3)
    await log.close()


@pytest.mark.anyio
@pytest.mark.parametrize("relation", ["reply_to", "caused_by"])
@pytest.mark.parametrize("target", ["missing", "self", "future"])
async def test_invalid_parent_relation_rolls_back_whole_batch(
    tmp_path: Path,
    relation: str,
    target: str,
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / f"{relation}-{target}.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    first_id = "message-first"
    target_id = {
        "missing": "message-absent",
        "self": first_id,
        "future": "message-future",
    }[target]
    original = _message(first_id)
    first = original.model_copy(
        update={
            "meta": original.meta.model_copy(update={relation: MessageId(target_id)})
        }
    )

    with pytest.raises(MessageLogValidationFailed) as captured:
        await commit_messages(
            log,
            command_id=CommandId(f"command-{relation}-{target}"),
            command_fingerprint=CommandFingerprint("2" * 64),
            expected_position=LogPosition(0),
            messages=(first, _message("message-future")),
        )
    assert captured.value.reason == "relation_target_is_not_prior"

    assert await log.high_water() == LogPosition(0)
    assert await log.get(MessageId("message-future")) is None
    await log.close()


async def _invoke_read_operation(
    log: SQLiteMessageLog,
    operation: str,
) -> None:
    if operation == "read_command_receipt":
        await log.read_command_receipt(CommandId("command-missing"))
        return
    if operation == "get":
        await log.get(MessageId("message-missing"))
        return
    if operation == "read_after":
        await log.read_after(LogPosition(0), limit=1)
        return
    if operation == "read_by_name":
        await log.read_by_name(
            parse_message_name("task.created"),
            after=LogPosition(0),
            limit=1,
        )
        return
    if operation == "read_named_before_time":
        await log.read_named_before_time(
            parse_message_name("task.created"),
            high_water=LogPosition(0),
            before=None,
            limit=1,
        )
        return
    if operation == "high_water":
        await log.high_water()
        return
    raise ValueError(f"unsupported test operation={operation!r}")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation",
    [
        "read_command_receipt",
        "get",
        "read_after",
        "read_by_name",
        "high_water",
    ],
)
async def test_public_operations_normalize_sqlite_failures(
    tmp_path: Path,
    operation: str,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / f"{operation}.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await sqlite_connections[log.path.resolve()].execute("DROP TABLE message_log")
    await sqlite_connections[log.path.resolve()].commit()

    with pytest.raises(MessageLogOperationFailed) as captured:
        await _invoke_read_operation(log, operation)

    assert captured.value.location == f"SQLiteMessageLog.{operation}"
    await log.close()


_CLOSED_OPERATIONS = (
    "commit_batch",
    "read_command_receipt",
    "get",
    "iter_after",
    "read_after",
    "read_by_name",
    "read_named_before_time",
    "read_history",
    "high_water",
    "read_current_state",
)


async def _invoke_operation(
    log: SQLiteMessageLog,
    operation: str,
    *,
    state_plan: ActorStateCommitPlan,
) -> None:
    if operation == "commit_batch":
        await log.commit_batch(
            command_id=CommandId("command-after-close"),
            command_name=CommandName("tests.after_close"),
            command_fingerprint=CommandFingerprint("d" * 64),
            messages=(_message("message-after-close"),),
            state_plan=state_plan,
        )
        return
    if operation == "iter_after":
        await anext(log.iter_after(LogPosition(0)))
        return
    if operation == "read_history":
        await log.read_history(after=LogPosition(0), limit=1)
        return
    if operation == "read_current_state":
        await log.read_current_state()
        return
    await _invoke_read_operation(log, operation)


@pytest.mark.anyio
@pytest.mark.parametrize("operation", _CLOSED_OPERATIONS)
async def test_every_operation_is_refused_once_the_log_is_closed(
    tmp_path: Path,
    operation: str,
) -> None:
    """Closure is a stated lifecycle outcome, not a driver accident.

    Releasing an Actor's runtime closes its log while readers may still be
    following it. Each operation must name itself, its store, and its scope so a
    reader can act on the lifecycle fact instead of decoding a driver message.
    """
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / f"closed-{operation}.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    state_plan = _commit_plan(await log.read_current_state())
    await log.close()

    with pytest.raises(MessageLogClosed) as captured:
        await _invoke_operation(log, operation, state_plan=state_plan)

    assert captured.value.location == f"SQLiteMessageLog.{operation}"
    assert captured.value.path == tmp_path / f"closed-{operation}.db"
    assert captured.value.scope is MessageScope.CONTEXT


@pytest.mark.anyio
async def test_closing_twice_is_one_completed_release(tmp_path: Path) -> None:
    """Teardown paths can converge on close; the second call is not a failure."""
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "closed-twice.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )

    await log.close()
    await log.close()

    with pytest.raises(MessageLogClosed):
        await log.high_water()


@pytest.mark.anyio
async def test_operations_are_refused_while_connection_release_is_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "closing.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    close_started = anyio.Event()
    release_close = anyio.Event()
    original_close = sqlite_connections[log.path.resolve()].close

    async def gated_close() -> None:
        close_started.set()
        await release_close.wait()
        await original_close()

    monkeypatch.setattr(sqlite_connections[log.path.resolve()], "close", gated_close)
    async with anyio.create_task_group() as group:
        group.start_soon(log.close)
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await close_started.wait()
                with pytest.raises(MessageLogClosed):
                    await log.high_water()
                with pytest.raises(MessageLogOperationFailed) as other_loop:
                    await anyio.to_thread.run_sync(
                        lambda: anyio.run(
                            SQLiteMessageLog.await_pending_closes, log.path
                        )
                    )
                assert (
                    other_loop.value.location == "SQLiteMessageLog.await_pending_closes"
                )
                assert other_loop.value.path == log.path
        finally:
            release_close.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS, shield=True):
                await log.close()


@pytest.mark.anyio
async def test_store_removal_guard_joins_every_open_handle_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    path = tmp_path / "multiple-handles.db"
    first = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    first_driver = sqlite_connections[first.path.resolve()]
    second = await SQLiteMessageLog.open(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    first_close_started = anyio.Event()
    release_first_close = anyio.Event()
    guard_started = anyio.Event()
    guard_finished = anyio.Event()
    original_close = first_driver.close

    async def gated_close() -> None:
        first_close_started.set()
        await release_first_close.wait()
        await original_close()

    async def removal_guard() -> None:
        guard_started.set()
        await SQLiteMessageLog.await_pending_closes(path)
        guard_finished.set()

    monkeypatch.setattr(first_driver, "close", gated_close)
    async with anyio.create_task_group() as group:
        group.start_soon(first.close)
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await first_close_started.wait()
                await second.close()
                group.start_soon(removal_guard)
                await guard_started.wait()
                await anyio.wait_all_tasks_blocked()
            assert not guard_finished.is_set()
        finally:
            release_first_close.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS, shield=True):
                await first.close()
                await second.close()
    assert guard_finished.is_set()
    await SQLiteMessageLog.await_pending_closes(path)


def _commit_plan(
    materialization: ActorCurrentStateMaterialization,
) -> ActorStateCommitPlan:
    root = materialization.root
    if root is None:
        raise ValueError(
            "test_sqlite_message_log._commit_plan: a freshly opened store must "
            "carry a current-state root"
        )
    return ActorStateCommitPlan(
        scope=root.scope,
        owner_id=root.owner_id,
        expected_position=LogPosition(0),
        resulting_position=LogPosition(1),
        required_partitions=tuple(
            descriptor.partition for descriptor in root.partitions
        ),
        partition_deltas=(),
    )


@pytest.mark.anyio
async def test_open_rejects_batch_indices_that_do_not_follow_log_order(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await commit_messages(
        log,
        command_id=CommandId("command-swapped"),
        command_fingerprint=CommandFingerprint("e" * 64),
        expected_position=LogPosition(0),
        messages=(_message("message-first"), _message("message-second")),
    )
    await log.close()
    with sqlite_transaction(path) as connection:
        connection.execute(
            "UPDATE message_log SET command_id = ? WHERE seq = 1",
            ("command-temporary",),
        )
        connection.execute(
            "UPDATE message_log SET batch_index = 0 WHERE seq = 2",
        )
        connection.execute(
            """
            UPDATE message_log
            SET command_id = ?, batch_index = 1
            WHERE seq = 1
            """,
            ("command-swapped",),
        )

    with pytest.raises(LegacyRuntimeStateDetected, match="row_invariant"):
        await SQLiteMessageLog.open(
            path,
            definitions=_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )


@pytest.mark.anyio
async def test_open_normalizes_sqlite_connection_failure_before_returning_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    provisioned = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await provisioned.close()

    def fail_connect(database: str | Path) -> aiosqlite.Connection:
        del database
        raise sqlite3.OperationalError("injected connect failure")

    monkeypatch.setattr(
        "perdura.infra.persistence.message_log.sqlite.aiosqlite.connect",
        fail_connect,
    )

    with pytest.raises(MessageLogOperationFailed) as captured:
        await SQLiteMessageLog.open(
            path,
            definitions=_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )

    assert captured.value.location == "SQLiteMessageLog.open"


@pytest.mark.anyio
async def test_open_validates_existing_store_without_blocking_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    initialized = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await initialized.close()
    validation_started = threading.Event()
    release_validation = threading.Event()

    original_validate = sqlite_module.validate_existing_store

    def controlled_validate(existing_path: Path) -> int:
        validation_started.set()
        if not release_validation.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise RuntimeError("structural validation blocked the event loop")
        return original_validate(existing_path)

    monkeypatch.setattr(sqlite_module, "validate_existing_store", controlled_validate)

    async with anyio.create_task_group() as task_group:
        opened: list[SQLiteMessageLog] = []

        async def open_existing_store() -> None:
            opened.append(
                await SQLiteMessageLog.open(
                    path,
                    definitions=_registry(),
                    scope=MessageScope.CONTEXT,
                    owner_id=ActorStateOwnerId("test-context"),
                )
            )

        task_group.start_soon(open_existing_store)
        validation_did_start = await anyio.to_thread.run_sync(
            validation_started.wait,
            1.0,
        )
        assert validation_did_start
        release_validation.set()

    assert len(opened) == 1
    await opened[0].close()


@pytest.mark.anyio
async def test_close_normalizes_and_retains_sqlite_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )

    async def fail_close() -> None:
        raise sqlite3.OperationalError("injected close failure")

    original_close = sqlite_connections[log.path.resolve()].close
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sqlite_connections[log.path.resolve()], "close", fail_close)
            with pytest.raises(MessageLogOperationFailed) as captured:
                await log.close()

        assert captured.value.location == "SQLiteMessageLog.close"
        with pytest.raises(MessageLogOperationFailed) as retried:
            await log.close()
        assert retried.value.reason == captured.value.reason
        with pytest.raises(MessageLogClosed):
            await log.high_water()
    finally:
        await original_close()


@pytest.mark.anyio
async def test_commit_normalizes_begin_failure_without_starting_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    """A BEGIN IMMEDIATE the driver refuses is translated and writes nothing.

    The refusal is real: a second connection holds the write lock and the
    log's busy timeout is zero, so every attempt's BEGIN IMMEDIATE fails with
    SQLite's own `database is locked` before any statement of the batch runs.
    """

    path = tmp_path / "domain.db"
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await sqlite_connections[log.path.resolve()].execute("PRAGMA busy_timeout = 0")
    lock_connection = sqlite3.connect(path, timeout=30)
    lock_connection.execute("BEGIN IMMEDIATE")

    try:
        with pytest.raises(MessageLogOperationFailed) as captured:
            await commit_messages(
                log,
                command_id=CommandId("command-begin-failure"),
                command_fingerprint=CommandFingerprint("a" * 64),
                expected_position=LogPosition(0),
                messages=(_message("message-begin-failure"),),
            )
    finally:
        lock_connection.close()

    try:
        assert captured.value.location == "SQLiteMessageLog.commit_batch"
        assert await log.high_water() == LogPosition(0)
    finally:
        await log.close()


@pytest.mark.anyio
async def test_commit_failure_rolls_back_before_connection_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )

    async def fail_commit() -> None:
        raise sqlite3.OperationalError("injected commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_connections[log.path.resolve()], "commit", fail_commit)
        with pytest.raises(MessageLogOperationFailed) as captured:
            await commit_messages(
                log,
                command_id=CommandId("command-commit-failure"),
                command_fingerprint=CommandFingerprint("b" * 64),
                expected_position=LogPosition(0),
                messages=(_message("message-commit-failure"),),
            )

    assert captured.value.location == "SQLiteMessageLog.commit_batch"
    assert await log.high_water() == LogPosition(0)
    await log.close()


@pytest.mark.anyio
async def test_commit_normalizes_rollback_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_connections: dict[Path, aiosqlite.Connection],
) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )

    async def fail_rollback() -> None:
        raise sqlite3.OperationalError("injected rollback failure")

    with monkeypatch.context() as patch:
        patch.setattr(sqlite_connections[log.path.resolve()], "rollback", fail_rollback)
        with pytest.raises(MessageLogOperationFailed) as captured:
            invalid = _message("message-rollback-failure").model_copy(
                update={"data": _PayloadV1(title="old payload")}
            )
            await commit_messages(
                log,
                command_id=CommandId("command-rollback-failure"),
                command_fingerprint=CommandFingerprint("c" * 64),
                expected_position=LogPosition(0),
                messages=(invalid,),
            )

    assert captured.value.location == "SQLiteMessageLog.commit_batch"
    await sqlite_connections[log.path.resolve()].rollback()
    assert await log.high_water() == LogPosition(0)
    await log.close()


_TIME_INDEX_NAME = "idx_message_log_name_time_seq"
_TIME_INDEX_SQL = (
    "CREATE INDEX idx_message_log_name_time_seq "
    "ON message_log (name, occurred_at DESC, seq DESC)"
)


def _canonical_store_contents(path: Path) -> tuple[tuple[tuple[object, ...], ...], ...]:
    with sqlite3.connect(path) as connection:
        return tuple(
            tuple(connection.execute(query))
            for query in (
                "SELECT * FROM message_log ORDER BY 1, 2",
                "SELECT * FROM actor_state_root ORDER BY 1, 2",
                "SELECT * FROM actor_state_partition ORDER BY 1, 2",
                "SELECT * FROM actor_state_record ORDER BY 1, 2",
            )
        )


async def _existing_time_test_store(path: Path) -> None:
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    messages = tuple(
        _message(f"timed-{index}").model_copy(
            update={
                "meta": _message(f"timed-{index}").meta.model_copy(
                    update={"at": OccurredAt(at)}
                )
            }
        )
        for index, at in enumerate((30.0, 10.0, 30.0, 20.0, 40.0), 1)
    )
    try:
        await commit_messages(
            log,
            command_id=CommandId("time-command"),
            command_fingerprint=CommandFingerprint("a" * 64),
            expected_position=LogPosition(0),
            messages=messages,
        )
    finally:
        await log.close()


@pytest.mark.anyio
async def test_named_time_read_pages_ties_clock_rollback_and_high_water(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    await _existing_time_test_store(path)
    log = await SQLiteMessageLog.open(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        first = await log.read_named_before_time(
            parse_message_name("task.created"),
            high_water=LogPosition(4),
            before=None,
            limit=1,
        )
        assert tuple(row[0] for row in first) == (LogPosition(3),)
        second = await log.read_named_before_time(
            parse_message_name("task.created"),
            high_water=LogPosition(4),
            before=message_log_contract.MessageTimeKey(
                occurred_at=OccurredAt(30.0), sequence=LogPosition(3)
            ),
            limit=2,
        )
        assert tuple(row[0] for row in second) == (LogPosition(1), LogPosition(4))
        last = await log.read_named_before_time(
            parse_message_name("task.created"),
            high_water=LogPosition(4),
            before=message_log_contract.MessageTimeKey(
                occurred_at=OccurredAt(20.0), sequence=LogPosition(4)
            ),
            limit=2,
        )
        assert tuple(row[0] for row in last) == (LogPosition(2),)
    finally:
        await log.close()


@pytest.mark.anyio
async def test_existing_no_time_index_read_only_refuses_capability_then_owner_initializes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "domain.db"
    await _existing_time_test_store(path)
    with sqlite3.connect(path) as connection:
        connection.execute(f"DROP INDEX IF EXISTS {_TIME_INDEX_NAME}")
    before = _canonical_store_contents(path)
    reader = await SQLiteMessageLog.open_read_only(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        assert await reader.high_water() == LogPosition(5)
        with pytest.raises(
            message_log_contract.MessageLogCapabilityUnavailable
        ) as captured:
            await reader.read_named_before_time(
                parse_message_name("task.created"),
                high_water=LogPosition(5),
                before=None,
                limit=2,
            )
        assert captured.value.capability == "named_time_read"
    finally:
        await reader.close()
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = ?",
            (_TIME_INDEX_NAME,),
        ).fetchone() == (0,)
    writer = await SQLiteMessageLog.open(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    await writer.close()
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT sql FROM sqlite_master WHERE name = ?",
            (_TIME_INDEX_NAME,),
        ).fetchone() == (_TIME_INDEX_SQL,)
    assert _canonical_store_contents(path) == before


@pytest.mark.anyio
@pytest.mark.parametrize(
    "invalid_index",
    [
        "CREATE INDEX idx_message_log_name_time_seq ON message_log (occurred_at)",
        "CREATE INDEX unexpected_time_index ON message_log (occurred_at)",
    ],
)
async def test_invalid_time_structure_is_refused_before_owner_ddl(
    tmp_path: Path,
    invalid_index: str,
) -> None:
    path = tmp_path / "domain.db"
    await _existing_time_test_store(path)
    with sqlite3.connect(path) as connection:
        connection.execute(f"DROP INDEX IF EXISTS {_TIME_INDEX_NAME}")
        connection.execute(invalid_index)
        before_schema = tuple(
            connection.execute("SELECT * FROM sqlite_master ORDER BY name")
        )
    before = _canonical_store_contents(path)
    with pytest.raises(LegacyRuntimeStateDetected):
        await SQLiteMessageLog.open(
            path,
            definitions=_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
        )
    with sqlite3.connect(path) as connection:
        assert (
            tuple(connection.execute("SELECT * FROM sqlite_master ORDER BY name"))
            == before_schema
        )
    assert _canonical_store_contents(path) == before


@pytest.mark.anyio
async def test_time_index_creation_failure_rolls_back_and_normal_open_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    await _existing_time_test_store(path)
    with sqlite3.connect(path) as connection:
        connection.execute(f"DROP INDEX IF EXISTS {_TIME_INDEX_NAME}")
    before = _canonical_store_contents(path)
    original_execute = aiosqlite.Connection.execute

    async def fail_after_create(
        connection: aiosqlite.Connection,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> aiosqlite.Cursor:
        cursor = await original_execute(connection, sql, parameters)
        if sql == _TIME_INDEX_SQL:
            await cursor.close()
            raise sqlite3.OperationalError("injected index initialization failure")
        return cursor

    with monkeypatch.context() as patch:
        patch.setattr(aiosqlite.Connection, "execute", fail_after_create)
        with pytest.raises(MessageLogOperationFailed):
            await SQLiteMessageLog.open(
                path,
                definitions=_registry(),
                scope=MessageScope.CONTEXT,
                owner_id=ActorStateOwnerId("test-context"),
            )
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = ?",
            (_TIME_INDEX_NAME,),
        ).fetchone() == (0,)
    assert _canonical_store_contents(path) == before
    log = await SQLiteMessageLog.open(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        page = await log.read_named_before_time(
            parse_message_name("task.created"),
            high_water=LogPosition(5),
            before=None,
            limit=1,
        )
        assert tuple(row[0] for row in page) == (LogPosition(5),)
    finally:
        await log.close()


@pytest.mark.anyio
async def test_named_time_pages_execute_bounded_indexed_seek_queries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "domain.db"
    await _existing_time_test_store(path)
    log = await SQLiteMessageLog.open(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    statements: list[tuple[str, tuple[object, ...]]] = []
    original_execute = aiosqlite.Connection.execute

    async def record_execute(
        connection: aiosqlite.Connection,
        sql: str,
        parameters: tuple[object, ...] = (),
    ) -> aiosqlite.Cursor:
        statements.append((sql, parameters))
        return await original_execute(connection, sql, parameters)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(aiosqlite.Connection, "execute", record_execute)
            first = await log.read_named_before_time(
                parse_message_name("task.created"),
                high_water=LogPosition(5),
                before=None,
                limit=1,
            )
            second = await log.read_named_before_time(
                parse_message_name("task.created"),
                high_water=LogPosition(5),
                before=message_log_contract.MessageTimeKey(
                    occurred_at=OccurredAt(30.0),
                    sequence=LogPosition(3),
                ),
                limit=1,
            )
        assert tuple(row[0] for row in first) == (LogPosition(5),)
        assert tuple(row[0] for row in second) == (LogPosition(1),)
        assert len(statements) <= 4
        reads = tuple(
            (sql, parameters)
            for sql, parameters in statements
            if sql.startswith("SELECT * FROM message_log")
        )
        assert len(reads) == 2
        with sqlite3.connect(path) as connection:
            plans = tuple(
                tuple(connection.execute("EXPLAIN QUERY PLAN " + sql, parameters))
                for sql, parameters in reads
            )
        for plan in plans:
            indexed_searches = tuple(
                str(row[3])
                for row in plan
                if str(row[3]).startswith(
                    "SEARCH message_log USING INDEX idx_message_log_name_time_seq"
                )
            )
            assert indexed_searches
        sql, parameters = reads[1]
        with sqlite3.connect(path) as connection:
            continuation_program = tuple(
                connection.execute("EXPLAIN " + sql, parameters)
            )
        seek_key_widths = tuple(
            row[5]
            for row in continuation_program
            if row[1] in {"SeekGE", "SeekGT", "SeekLE", "SeekLT"}
        )
        # Equal-time pages must seek the sequence component too.
        assert "3" in seek_key_widths
    finally:
        await log.close()


@pytest.mark.parametrize(
    "values",
    [
        {"occurred_at": -1.0, "sequence": 1},
        {"occurred_at": float("nan"), "sequence": 1},
        {"occurred_at": float("inf"), "sequence": 1},
        {"occurred_at": "1", "sequence": 1},
        {"occurred_at": 1.0, "sequence": 0},
        {"occurred_at": 1.0, "sequence": True},
        {"occurred_at": 1.0, "sequence": "1"},
    ],
)
def test_message_time_key_refuses_invalid_boundary_values(
    values: dict[str, object],
) -> None:
    with pytest.raises(ValueError):
        message_log_contract.MessageTimeKey.model_validate(values)


@pytest.mark.anyio
@pytest.mark.parametrize("limit", [True, 0, -1])
async def test_named_time_public_read_refuses_invalid_limit(
    tmp_path: Path,
    limit: int,
) -> None:
    path = tmp_path / "domain.db"
    await _existing_time_test_store(path)
    log = await SQLiteMessageLog.open(
        path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
    )
    try:
        with pytest.raises(MessageLogValidationFailed):
            await log.read_named_before_time(
                parse_message_name("task.created"),
                high_water=LogPosition(5),
                before=None,
                limit=limit,
            )
    finally:
        await log.close()


@pytest.mark.anyio
async def test_existing_only_open_does_not_recreate_a_store_removed_after_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "domain.db"
    writer = await SQLiteMessageLog.create_exclusive(
        db_path,
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await writer.close()
    original = sqlite_module.validate_existing_store

    def remove_after_validation(path: Path) -> None:
        original(path)
        path.unlink()

    monkeypatch.setattr(
        sqlite_module, "validate_existing_store", remove_after_validation
    )
    with pytest.raises(MessageLogOperationFailed):
        await SQLiteMessageLog.open(
            db_path,
            definitions=_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId("test-context"),
            existing_only=True,
        )
    assert not db_path.exists()


@pytest.mark.anyio
async def test_a_colliding_short_message_identity_is_refused_and_leaves_the_original(
    tmp_path: Path,
) -> None:
    first_command = CommandId("command-short-first")
    short_id = str(derive_message_id(first_command, 0))
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "domain.db",
        definitions=_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId("test-context"),
        initial_plan=_initial_plan(),
    )
    await commit_messages(
        log,
        command_id=first_command,
        command_fingerprint=CommandFingerprint("d" * 64),
        expected_position=LogPosition(0),
        messages=(_message(short_id),),
    )

    with pytest.raises(MessageLogValidationFailed) as captured:
        await commit_messages(
            log,
            command_id=CommandId("command-short-other"),
            command_fingerprint=CommandFingerprint("e" * 64),
            expected_position=LogPosition(1),
            messages=(_message(short_id),),
        )

    assert captured.value.reason == "message_id_already_committed"
    assert await log.high_water() == LogPosition(1)
    stored = await log.get(MessageId(short_id))
    assert stored is not None
    await log.close()
