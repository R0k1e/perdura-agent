"""Async SQLite adapter for the single append-only MessageLog authority."""

from __future__ import annotations

import asyncio
import json
import random
import sqlite3
import threading
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Iterable,
    Mapping,
)
from contextlib import asynccontextmanager
from enum import StrEnum, unique
from functools import partial
from itertools import batched
from math import isfinite
from pathlib import Path
from typing import ClassVar, Final

import aiosqlite
import anyio
import anyio.to_thread
from anyio.lowlevel import checkpoint
from loguru import logger
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import (
    MessageHistoryPage,
    MessageHistoryRecord,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.persistence.message_log.recorded_posts import with_recorded_post
from perdura.infra.persistence.message_log.store_publication import (
    MessageLogStoreAlreadyExists,
    StoreIdentity,
    publish_owned_reservation,
    remove_owned_reservation,
    require_owned_reservation,
    reserve_store_exclusively,
)
from perdura.infra.process.exhausted_resource import (
    failure_to_try_again,
    require_free_descriptors,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.change_views import (
    context_change_slot,
    context_change_views,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptRecorded,
)
from perdura.kernel.context.message_migrations import (
    context_message_version,
    is_retired_fact,
    may_be_retired_fact,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
)
from perdura.kernel.context.work.models import WorkCancelled, WorkCompleted
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.messaging.command import (
    Command,
    CommandFingerprint,
    is_command_fingerprint,
)
from perdura.kernel.messaging.definition_digest import definitions_digest
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import (
    DefinitionRegistryNotClosedError,
    MessageDefinitionRegistry,
)
from perdura.kernel.messaging.log_owner import (
    LogOwnerId,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    CommandIdReuseDetected,
    MessageLogCapabilityUnavailable,
    MessageLogClosed,
    MessageLogCommitRolledBack,
    MessageLogDecodeFailed,
    MessageLogOperationFailed,
    MessageLogPage,
    MessageLogValidationFailed,
    MessageTimeKey,
    PositionedMessage,
    StoreRefused,
)
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.kernel.messaging.projected_identity import projected_slot
from perdura.kernel.messaging.row_commands import CommittedCommand
from perdura.kernel.messaging.rows import RowReader, RowStore, Transaction
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.exit_receipts import EXIT_RECEIPT_FIELDS, step_exit_receipt
from perdura.kernel.run.idle import run_idle_view
from perdura.kernel.run.messages import (
    RUN_IDLE,
    STEP_EXIT_RECORDED,
)
from perdura.kernel.syscall.messages import (
    SETTLEMENT_OUTCOME_BY_MESSAGE,
    SYSCALL_SUCCEEDED,
    SyscallSucceeded,
)
from perdura.kernel.syscall.readiness import terminal_readiness
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    SchemaVersion,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, ValidationError

from .bound_rows import bound_rows
from .codec import (
    RUN_CONFIGURATION_MESSAGE_NAMES,
    StoredRow,
    canonical_json,
    decode_history_record,
    decode_stored_message,
    encode_message_payload,
    stored_row,
)
from .history_check import record_typed_checked_on, typed_checked_through_on
from .object_rows import CommandRows, SQLiteRows
from .operation import (
    run_on_connection_thread,
    shielded_close_after_failure,
    shielded_rollback_after_failure,
    translate_sqlite_errors,
)
from .payload_bytes import encode_payload_bytes
from .prompt_sections import hydrate_prompt_sections_on, store_prompt_sections_on
from .result_bodies import compacted_result_payload, publish_result_body
from .schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
    HIGH_WATER_QUERY,
    NAMED_TIME_INDEX,
    initialize_auxiliary_storage,
    initialize_store,
    readonly_uri,
    row_owner_on,
    stored_scope_on,
    validate_existing_store,
)
from .step_observations import RetainedStepCapture, hydrate_step_exit
from .work_terminal import (
    first_work_terminal_after_on,
    latest_work_terminal_on,
    read_work_terminal_on,
    write_work_terminal_on,
)

# `execute` retries only a locked-database condition (`sqlite3.
# OperationalError`), and only this many total attempts. This bound is a fixed
# contract (spec: a-transient-write-failure-is-retried), not a runtime-tunable
# setting: it is deliberately not a constructor parameter, config field, or
# environment variable. Every other `sqlite3.DatabaseError` (IntegrityError, a
# malformed disk image, ...) is durable damage and is never retried.
_COMMIT_MAX_ATTEMPTS: Final[int] = 3
_COMMIT_RETRY_BASE_SECONDS: Final[float] = 0.1
_COMMIT_RETRY_MULTIPLIER: Final[float] = 2.0
_COMMIT_RETRY_CAP_SECONDS: Final[float] = 0.5

# Jitter only needs to decorrelate retrying Jobs, not resist prediction, but
# `random.Random`'s default MT19937 instance is still the wrong tool to reach
# for: `random.SystemRandom` draws from `os.urandom` and is not flagged by the
# static gate's `S311` rule, so no `noqa` is needed to bypass it.
_COMMIT_RETRY_JITTER = random.SystemRandom()


def _commit_retry_delay_seconds(completed_attempt: int) -> float:
    """Bounded exponential backoff with full jitter for one failed attempt.

    `completed_attempt` is the 1-indexed attempt that just failed. Jitter is
    full (`uniform(0, capped)`) so several Jobs contending on the same store
    do not re-collide in lockstep.
    """

    raw_delay = _COMMIT_RETRY_BASE_SECONDS * (
        _COMMIT_RETRY_MULTIPLIER ** max(0, completed_attempt - 1)
    )
    capped_delay = min(_COMMIT_RETRY_CAP_SECONDS, raw_delay)
    return _COMMIT_RETRY_JITTER.uniform(0.0, capped_delay)


async def _sleep_before_commit_retry(seconds: float) -> None:
    """Await one backoff wait; the sole seam tests replace to run instantly.

    A cancellation delivered while this is pending is not caught here: it
    propagates unchanged out of `anyio.sleep`, abandoning the retry.
    """

    await anyio.sleep(seconds)


@unique
class _MessageRelation(StrEnum):
    REPLY_TO = "reply_to"
    CAUSED_BY = "caused_by"


class _CommandReceiptRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int
    command_id: str
    command_fingerprint: str
    batch_index: int
    batch_size: int
    message_id: str


class _AttemptOutcome(BaseModel):
    """What one commit attempt left on the connection's thread.

    `commit_pending` is true when the attempt's transaction is still open and
    only COMMIT remains; false when it was an idempotent replay and has
    already rolled back.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt: AppendReceipt
    commit_pending: bool


_LOGICAL_NAME_ANCHORS = {
    **{name: (STEP_EXIT_RECORDED,) for name in (*EXIT_RECEIPT_FIELDS, RUN_IDLE)},
    HANDLE_READY: (HANDLE_READY, SYSCALL_SUCCEEDED, *SETTLEMENT_OUTCOME_BY_MESSAGE),
    CONTEXT_CHANGED: (
        CONTEXT_CHANGED,
        WORK_CREATED,
        WORK_STARTED,
        WORK_COMPLETED,
    ),
}


def _named_views(
    name: MessageName, row: StoredRow, fact: PositionedMessage
) -> MessageLogPage:
    if fact[2].meta.name == name:
        return (fact,)
    position, _, message = fact
    if name == CONTEXT_CHANGED:
        return tuple(
            _positioned_view(position, notice)
            for notice in context_change_views(message)
        )
    if name == HANDLE_READY:
        ready = terminal_readiness(message)
        return () if ready is None else (_positioned_view(position, ready),)
    view = _positioned_exit_view(name, row, fact)
    return () if view is None else (view,)


def _positioned_view(position: LogPosition, view: Message) -> PositionedMessage:
    """A view is built in its own current shape, whatever its anchor's version."""

    return position, context_message_version(view.meta.name), view


def _stored_projection_exists(row: StoredRow, kind: str, ordinal: int) -> bool:
    data = json.loads(row.data_json)
    if ordinal != 0:
        return False
    if row.name == STEP_EXIT_RECORDED:
        return (
            kind in {"idle", *EXIT_RECEIPT_FIELDS.values()}
            and data.get(kind) is not None
        )
    if row.name in _LOGICAL_NAME_ANCHORS[HANDLE_READY][1:]:
        return kind == "handle_ready" and data.get("handle_ready") is not None
    if row.name in (WORK_CREATED, WORK_STARTED, WORK_COMPLETED):
        return kind == "context_change" and data.get("context_change") is not None
    return False


def _in_batch_projection_exists(anchor: Message, target: MessageId) -> bool:
    slot = projected_slot(target)
    if slot is None:
        return False
    _, kind, ordinal = slot
    if kind == "context_change":
        return context_change_slot(anchor, ordinal) is not None
    if ordinal != 0:
        return False
    if kind == "handle_ready":
        return terminal_readiness(anchor) is not None
    # Idle occurs at the batch tail. A physical sibling cannot cite it.
    return any(
        field == kind and step_exit_receipt(anchor, name) is not None
        for name, field in EXIT_RECEIPT_FIELDS.items()
    )


def _view_index(message: Message) -> int:
    slot = projected_slot(message.meta.id)
    return 0 if slot is None else slot[2]


def _may_hold_named_view(row: StoredRow, name: MessageName) -> bool:
    if row.name == name:
        return True
    if name == CONTEXT_CHANGED:
        field = "context_change"
    elif name == HANDLE_READY:
        field = "handle_ready"
    else:
        field = "idle" if name == RUN_IDLE else EXIT_RECEIPT_FIELDS[name]
    return bool(json.loads(row.data_json).get(field))


def _positioned_idle(
    anchor: StoredRow, positioned: PositionedMessage
) -> PositionedMessage | None:
    idle = run_idle_view(positioned[2])
    if idle is None:
        return None
    tail = LogPosition(anchor.seq + anchor.batch_size - anchor.batch_index - 1)
    return _positioned_view(tail, idle)


class SQLiteMessageLog:
    """One serialized async connection to an exact current-generation scoped log."""

    _close_results: ClassVar[dict[Path, set[asyncio.Task[None]]]] = {}
    _close_results_lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(
        self,
        *,
        path: Path,
        connection: aiosqlite.Connection,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: LogOwnerId,
        owner_database: Path | None = None,
    ) -> None:
        self._path = path
        self._connection = connection
        self._definitions = definitions
        self._scope = scope
        self._owner_id = owner_id
        self._owner_database = owner_database
        self._operation_lock = anyio.Lock()
        self._closing = False
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    def _require_open(self, location: str) -> None:
        if self._closing or self._closed:
            raise MessageLogClosed(
                location=location,
                path=self._path,
                scope=self._scope,
            )

    @asynccontextmanager
    async def _locked(self, location: str) -> AsyncIterator[None]:
        """Serialize an operation and refuse it once connection release starts.

        The first check does not wait behind a stalled close holding the lock.
        The second orders an already queued operation against closure.
        """

        self._require_open(location)
        async with self._operation_lock:
            self._require_open(location)
            yield

    @asynccontextmanager
    async def _operation(self, location: str) -> AsyncIterator[None]:
        """Serialize one operation and map its driver failures at one location."""

        async with self._locked(location):
            with translate_sqlite_errors(location=location, path=self._path):
                yield

    @property
    def path(self) -> Path:
        """Canonical store path for diagnostics at persistence boundaries."""

        return self._path

    @property
    def scope(self) -> MessageScope:
        return self._scope

    @property
    def owner_id(self) -> LogOwnerId:
        return self._owner_id

    @classmethod
    async def open(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: LogOwnerId,
        validate_history: bool = True,
        existing_only: bool = False,
    ) -> SQLiteMessageLog:
        """Open an exact current store, optionally refusing absent storage."""

        if not isinstance(definitions, EffectiveMessageDefinitionRegistry):
            raise DefinitionRegistryNotClosedError(
                "SQLiteMessageLog.open: expected the closed stable effective "
                "MessageDefinition resolver before filesystem access; "
                f"path={str(path)!r} scope={scope.value!r}"
            )
        resolved_path = path.parent.resolve() / path.name
        if not existing_only and not resolved_path.exists():
            try:
                return await cls.create_exclusive(
                    resolved_path,
                    definitions=definitions,
                    scope=scope,
                    owner_id=owner_id,
                )
            except MessageLogStoreAlreadyExists:
                pass
            except MessageLogOperationFailed as error:
                raise MessageLogOperationFailed(
                    location="SQLiteMessageLog.open",
                    path=resolved_path,
                    reason=error.reason,
                ) from error
        require_free_descriptors()
        await anyio.to_thread.run_sync(validate_existing_store, resolved_path)

        connection: aiosqlite.Connection | None = None
        try:
            with translate_sqlite_errors(
                location="SQLiteMessageLog.open",
                path=resolved_path,
            ):
                connection = (
                    await aiosqlite.connect(
                        f"{resolved_path.as_uri()}?mode=rw", uri=True
                    )
                    if existing_only
                    else await aiosqlite.connect(resolved_path)
                )
                await connection.execute("PRAGMA busy_timeout = 5000")
                await connection.execute("PRAGMA foreign_keys = ON")
                await connection.execute("PRAGMA journal_mode=WAL")
                await connection.execute("PRAGMA synchronous=NORMAL")
        except BaseException as failure:
            if connection is not None:
                await shielded_close_after_failure(connection, failure)
            raise
        if connection is None:
            raise RuntimeError(
                "SQLiteMessageLog.open: connection missing after successful open; "
                f"path={str(resolved_path)!r}"
            )
        message_log = cls(
            path=resolved_path,
            connection=connection,
            definitions=definitions,
            scope=scope,
            owner_id=owner_id,
        )
        try:
            if validate_history:
                await message_log._validate_typed_history()
            await message_log._admit_owner()
            with translate_sqlite_errors(
                location="SQLiteMessageLog.open",
                path=resolved_path,
            ):
                await initialize_auxiliary_storage(connection, path=resolved_path)
        except BaseException as failure:
            await shielded_close_after_failure(connection, failure)
            raise
        return message_log

    @classmethod
    async def create_exclusive(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: LogOwnerId,
        first_rows: Callable[[RowStore], object] | None = None,
    ) -> SQLiteMessageLog:
        """Exclusively create one exact current store and return its owner.

        `first_rows` writes the objects a Context starts with. They commit
        before the store exists under its name.
        """

        if not isinstance(definitions, EffectiveMessageDefinitionRegistry):
            raise DefinitionRegistryNotClosedError(
                "SQLiteMessageLog.create_exclusive: expected the closed stable "
                "effective MessageDefinition resolver before filesystem access; "
                f"path={str(path)!r} scope={scope.value!r}"
            )
        if (first_rows is not None) != (scope is MessageScope.CONTEXT):
            raise ValueError(
                "A Context store starts with its rows, an Instance store empty"
            )
        resolved_path = path.parent.resolve() / path.name
        reservation_path, reservation_identity = await anyio.to_thread.run_sync(
            reserve_store_exclusively,
            resolved_path,
        )
        connection: aiosqlite.Connection | None = None
        try:
            with translate_sqlite_errors(
                location="SQLiteMessageLog.create_exclusive",
                path=resolved_path,
            ):
                connection = await aiosqlite.connect(reservation_path)
                await connection.execute("PRAGMA busy_timeout = 5000")
                await connection.execute("PRAGMA foreign_keys = ON")
                await connection.execute("PRAGMA journal_mode=WAL")
                await connection.execute("PRAGMA synchronous=NORMAL")
                await initialize_store(
                    connection,
                    first_rows=first_rows,
                    owner_id=owner_id,
                    path=resolved_path,
                )
                await connection.close()
                connection = None
                await anyio.to_thread.run_sync(
                    publish_owned_reservation,
                    reservation_path,
                    resolved_path,
                    reservation_identity,
                )
                connection = await aiosqlite.connect(resolved_path)
                await connection.execute("PRAGMA busy_timeout = 5000")
                await connection.execute("PRAGMA foreign_keys = ON")
                await connection.execute("PRAGMA journal_mode=WAL")
                await connection.execute("PRAGMA synchronous=NORMAL")
                await anyio.to_thread.run_sync(
                    require_owned_reservation,
                    resolved_path,
                    reservation_identity,
                )
        except BaseException as failure:
            if connection is not None:
                await shielded_close_after_failure(connection, failure)
            await _shielded_remove_owned_reservation(
                resolved_path,
                reservation_identity,
                failure,
            )
            await _shielded_remove_owned_reservation(
                reservation_path,
                reservation_identity,
                failure,
            )
            raise
        if connection is None:
            missing_connection = RuntimeError(
                "SQLiteMessageLog.create_exclusive: connection missing after "
                "successful initialization; "
                f"path={str(resolved_path)!r}"
            )
            await _shielded_remove_owned_reservation(
                resolved_path,
                reservation_identity,
                missing_connection,
            )
            await _shielded_remove_owned_reservation(
                reservation_path,
                reservation_identity,
                missing_connection,
            )
            raise missing_connection
        return cls(
            path=resolved_path,
            connection=connection,
            definitions=definitions,
            scope=scope,
            owner_id=owner_id,
        )

    @classmethod
    async def open_read_only(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: LogOwnerId,
        validate_history: bool = True,
        owner_database: Path | None = None,
    ) -> SQLiteMessageLog:
        """Open one coherent live snapshot without exposing a write path.

        Recovery may defer typed-history validation until current state has
        installed the exact definitions pinned by that state.
        """

        if not isinstance(definitions, EffectiveMessageDefinitionRegistry):
            raise DefinitionRegistryNotClosedError(
                "SQLiteMessageLog.open_read_only: expected the closed stable "
                "effective MessageDefinition resolver; "
                f"path={str(path)!r} scope={scope.value!r}"
            )
        resolved_path = path.parent.resolve() / path.name
        require_free_descriptors()
        await anyio.to_thread.run_sync(validate_existing_store, resolved_path)
        uri = readonly_uri(resolved_path)
        connection: aiosqlite.Connection | None = None
        try:
            with translate_sqlite_errors(
                location="SQLiteMessageLog.open_read_only",
                path=resolved_path,
            ):
                connection = await aiosqlite.connect(uri, uri=True)
                await connection.execute("PRAGMA busy_timeout = 5000")
                await connection.execute("PRAGMA foreign_keys = ON")
                await connection.execute("PRAGMA query_only = ON")
                await connection.execute("BEGIN")
            message_log = cls(
                path=resolved_path,
                connection=connection,
                definitions=definitions,
                scope=scope,
                owner_id=owner_id,
                owner_database=owner_database,
            )
            if validate_history:
                await message_log._validate_typed_history()
            await message_log._admit_owner()
            return message_log
        except BaseException as failure:
            if connection is not None:
                await shielded_close_after_failure(connection, failure)
            raise

    async def _admit_owner(self) -> None:
        """Refuse a store of another scope or Context."""

        stored_scope = await run_on_connection_thread(self._connection, stored_scope_on)
        if stored_scope is not self._scope:
            raise StoreRefused(
                path=self._path,
                scope=self._scope,
                reason=f"the store belongs to another scope; stored={stored_scope!r}",
            )
        if self._scope is MessageScope.INSTANCE:
            return
        row_owner = await run_on_connection_thread(self._connection, row_owner_on)
        if row_owner != self._owner_id:
            raise StoreRefused(
                path=self._path,
                scope=self._scope,
                reason=(
                    "the store belongs to another Context; "
                    f"requested={self._owner_id!r} stored={row_owner!r}"
                ),
            )

    async def first_work_terminal_after(
        self, work_item_id: WorkItemId, *, after: LogPosition, through: LogPosition
    ) -> WorkTerminal | None:
        async with self._operation("SQLiteMessageLog.first_work_terminal_after"):
            return await run_on_connection_thread(
                self._connection,
                partial(
                    first_work_terminal_after_on,
                    context_id=ContextId(str(self._owner_id)),
                    work_item_id=work_item_id,
                    after=after,
                    through=through,
                ),
            )

    async def read_work_terminal(
        self,
        work_item_id: WorkItemId,
        terminal_message_id: MessageId,
        *,
        through: LogPosition,
    ) -> WorkTerminal | None:
        async with self._operation("SQLiteMessageLog.read_work_terminal"):
            return await run_on_connection_thread(
                self._connection,
                partial(
                    read_work_terminal_on,
                    context_id=ContextId(str(self._owner_id)),
                    work_item_id=work_item_id,
                    terminal_message_id=terminal_message_id,
                    through=through,
                ),
            )

    async def latest_work_terminal(
        self, work_item_id: WorkItemId, *, through: LogPosition
    ) -> WorkTerminal | None:
        async with self._operation("SQLiteMessageLog.latest_work_terminal"):
            return await run_on_connection_thread(
                self._connection,
                partial(
                    latest_work_terminal_on,
                    context_id=ContextId(str(self._owner_id)),
                    work_item_id=work_item_id,
                    through=through,
                ),
            )

    async def validate_typed_history(self) -> None:
        """Validate every retained Message against the installed registry."""

        await self._validate_typed_history()

    async def execute[TxT: Transaction](
        self,
        command: Command,
        fingerprint: CommandFingerprint,
        run: Callable[[RowStore, LogPosition], TxT],
    ) -> CommittedCommand[TxT]:
        """Run one Command inside the write transaction and commit what it wrote.

        `run` reads and writes rows on the connection's thread and returns the
        transaction that holds its facts. The rows, the facts and the receipt
        commit together; a Command that already committed runs nothing.
        """

        _require_fingerprint(fingerprint)
        ran: list[TxT] = []

        def attempt(connection: sqlite3.Connection) -> _AttemptOutcome:
            ran.clear()
            connection.execute("BEGIN IMMEDIATE")
            start, prior = self._start_on(connection, command, fingerprint)
            if prior is not None:
                connection.rollback()
                return _AttemptOutcome(receipt=prior, commit_pending=False)
            rows = CommandRows(
                connection, LogPosition(start + 1), owner_database=self._path
            )
            tx = run(rows, start)
            positions = self._append_facts_on(
                connection, command, fingerprint, tx, rows
            )
            ran.append(tx)
            return _AttemptOutcome(
                receipt=AppendReceipt(
                    first_position=positions[0],
                    last_position=positions[-1],
                    message_ids=tuple(message.meta.id for message in tx.facts),
                ),
                commit_pending=True,
            )

        async with self._locked("SQLiteMessageLog.execute"):
            receipt = await self._commit_with_retry_locked(command.command_id, attempt)
            if ran and ran[0].tombstones:
                await self._truncate_wal_locked()
        return CommittedCommand(receipt, ran[0] if ran else None)

    def _start_on(
        self,
        connection: sqlite3.Connection,
        command: Command,
        fingerprint: CommandFingerprint,
    ) -> tuple[LogPosition, AppendReceipt | None]:
        """Where the log stands, and the receipt of this Command if it committed."""

        raw_rows = _fetch_all(connection, _COMMAND_START_SQL, (command.command_id,))
        start = self._high_water_from_row(raw_rows[0])
        prior = self._command_receipt_from_rows(
            command.command_id,
            tuple(tuple(row)[1:] for row in raw_rows if row[1] is not None),
        )
        if prior is None:
            return start, None
        if prior.command_fingerprint != fingerprint:
            raise CommandIdReuseDetected(
                command_id=command.command_id,
                command_name=command.name,
                stored_fingerprint=prior.command_fingerprint,
                requested_fingerprint=fingerprint,
            )
        return start, prior.receipt

    def _append_facts_on(
        self,
        connection: sqlite3.Connection,
        command: Command,
        fingerprint: CommandFingerprint,
        tx: Transaction,
        rows: CommandRows,
    ) -> tuple[LogPosition, ...]:
        """Write the rows of one Command, and its facts at the positions it was told."""

        messages = tuple(tx.facts)
        if tx.tombstones:
            connection.execute("PRAGMA secure_delete=ON")
        committed = self._committed_messages_on(connection, rows, messages)
        self._validate_messages(messages, committed=committed)
        positions = self._insert_messages_on(
            connection,
            command_id=command.command_id,
            command_name=command.name,
            command_fingerprint=fingerprint,
            messages=messages,
        )
        if positions[0] != tx.start_position + 1:
            raise ValueError(
                "The log did not continue at the position the Command read; "
                f"path={self._path} started_at={tx.start_position} "
                f"appended_at={positions[0]}"
            )
        if self._scope is MessageScope.CONTEXT:
            self._write_work_terminals_on(connection, positions, messages)
        self._write_tombstones_on(connection, tuple(tx.tombstones))
        return positions

    def _write_work_terminals_on(
        self,
        connection: sqlite3.Connection,
        positions: tuple[LogPosition, ...],
        messages: tuple[Message, ...],
    ) -> None:
        """Index each end of a WorkItem, which its delegator takes in order."""

        for position, message in zip(positions, messages, strict=True):
            if isinstance(message.data, WorkCompleted | WorkCancelled):
                write_work_terminal_on(
                    connection,
                    WorkTerminal.from_fact(
                        context_id=ContextId(str(self._owner_id)),
                        position=position,
                        message_id=message.meta.id,
                        occurred_at=message.meta.at,
                        fact=message.data,
                    ),
                )

    async def read_rows[ReadT](
        self, read: Callable[[RowStore, LogPosition], ReadT]
    ) -> ReadT:
        """Read rows of one committed position on the connection's thread."""

        def on_connection(connection: sqlite3.Connection) -> ReadT:
            position = self._high_water_on(connection)
            rows = SQLiteRows(connection, position, owner_database=self._path)
            return read(rows, position)

        async with self._operation("SQLiteMessageLog.read_rows"):
            return await run_on_connection_thread(self._connection, on_connection)

    async def read_command_receipt(
        self,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        async with self._operation("SQLiteMessageLog.read_command_receipt"):
            return await run_on_connection_thread(
                self._connection,
                partial(self._command_receipt_on, command_id=command_id),
            )

    async def get(self, message_id: MessageId) -> PositionedMessage | None:
        async with self._operation("SQLiteMessageLog.get"):
            cursor = await self._connection.execute(
                "SELECT * FROM message_log WHERE message_id = ?",
                (_physical_message_id(message_id),),
            )
            raw_row = await cursor.fetchone()
            await cursor.close()
            if raw_row is None:
                return None
            row = self._stored_row(raw_row)
            if _holds_retired_fact(row):
                return None
            positioned = await self._positioned_message(row)
            return _requested_message(message_id, row, positioned)

    async def get_many(
        self,
        message_ids: tuple[MessageId, ...],
    ) -> Mapping[MessageId, PositionedMessage]:
        if not message_ids:
            return {}
        requested: dict[MessageId, set[MessageId]] = {}
        for message_id in message_ids:
            requested.setdefault(_physical_message_id(message_id), set()).add(
                message_id
            )
        async with self._operation("SQLiteMessageLog.get_many"):
            cursor = await self._connection.execute(
                "SELECT * FROM message_log WHERE message_id IN "
                "(SELECT value FROM json_each(?))",
                (json.dumps(tuple(requested)),),
            )
            raw_rows = await cursor.fetchall()
            await cursor.close()
            rows = tuple(self._stored_row(raw_row) for raw_row in raw_rows)
            resolved: dict[MessageId, PositionedMessage] = {}
            configuration_cache: dict[str, ResolvedContext] = {}
            step_cache: dict[MessageId, RetainedStepCapture] = {}
            for row in rows:
                if _holds_retired_fact(row):
                    continue
                positioned = await self._positioned_message(
                    row, configuration_cache=configuration_cache, step_cache=step_cache
                )
                for message_id in requested[positioned[2].meta.id]:
                    fact = _requested_message(message_id, row, positioned)
                    if fact is not None:
                        resolved[message_id] = fact
            return resolved

    async def message_positions(
        self, message_ids: tuple[MessageId, ...], *, through: LogPosition
    ) -> dict[MessageId, int]:
        if not message_ids:
            return {}
        anchors = json.dumps(
            tuple(
                dict.fromkeys(
                    _physical_message_id(identity) for identity in message_ids
                )
            )
        )

        def read(connection: sqlite3.Connection) -> list[tuple[str, int]]:
            return connection.execute(
                "SELECT message_id, seq FROM message_log WHERE seq <= ? "
                "AND message_id IN (SELECT value FROM json_each(?))",
                (through, anchors),
            ).fetchall()

        async with self._operation("SQLiteMessageLog.message_positions"):
            rows = await run_on_connection_thread(self._connection, read)
        by_anchor = {
            MessageId(str(identity)): int(position) for identity, position in rows
        }
        return {
            identity: by_anchor[anchor]
            for identity in message_ids
            if (anchor := _physical_message_id(identity)) in by_anchor
        }

    async def iter_after(
        self,
        position: LogPosition,
    ) -> AsyncGenerator[PositionedMessage]:
        """Stream bounded SQLite pages while decoding each row at consumption."""

        async with self._locked("SQLiteMessageLog.iter_after"):
            with translate_sqlite_errors(
                location="SQLiteMessageLog.iter_after.open",
                path=self._path,
            ):
                cursor = await self._connection.execute(
                    "SELECT * FROM message_log WHERE seq > ? ORDER BY seq",
                    (position,),
                )
            try:
                while True:
                    with translate_sqlite_errors(
                        location="SQLiteMessageLog.iter_after.fetch",
                        path=self._path,
                    ):
                        raw_rows = await cursor.fetchmany(256)
                    if not raw_rows:
                        return
                    for row in await self._positioned_messages(raw_rows):
                        yield row
            finally:
                with translate_sqlite_errors(
                    location="SQLiteMessageLog.iter_after.close",
                    path=self._path,
                ):
                    await cursor.close()

    async def read_after(
        self,
        position: LogPosition,
        *,
        limit: int,
    ) -> MessageLogPage:
        _require_page_limit(limit)
        async with self._operation("SQLiteMessageLog.read_after"):
            return await self._current_page(
                "SELECT * FROM message_log WHERE seq > ? ORDER BY seq LIMIT ?",
                lambda after, count: (after, count),
                after=position,
                limit=limit,
            )

    async def read_by_name(
        self,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
        after_subposition: int | None = None,
    ) -> MessageLogPage:
        _require_page_limit(limit)
        async with self._operation("SQLiteMessageLog.read_by_name"):
            if name in _LOGICAL_NAME_ANCHORS:
                return await self._read_named_views(
                    name, limit=limit, after=after, after_subposition=after_subposition
                )
            return await self._current_page(
                """
                SELECT * FROM message_log
                WHERE name = ? AND seq > ?
                ORDER BY seq
                LIMIT ?
                """,
                lambda position, count: (name, position, count),
                after=after,
                limit=limit,
            )

    async def _current_page(
        self,
        sql: str,
        parameters: Callable[[LogPosition, int], tuple[object, ...]],
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        """Fill one page in log order, passing over retired facts.

        A page shorter than its limit means the log has no more rows, so rows
        with no current form are replaced by the ones after them.
        """

        page: list[PositionedMessage] = []
        while True:
            wanted = limit - len(page)
            cursor = await self._connection.execute(sql, parameters(after, wanted))
            raw_rows = tuple(await cursor.fetchall())
            await cursor.close()
            page.extend(await self._positioned_messages(raw_rows))
            if len(page) == limit or len(raw_rows) < wanted:
                return tuple(page)
            after = LogPosition(self._stored_row(raw_rows[-1]).seq)

    async def _read_named_views(
        self,
        name: MessageName,
        *,
        limit: int,
        after: LogPosition | None = None,
        after_subposition: int | None = None,
        high_water: LogPosition | None = None,
        before: MessageTimeKey | None = None,
        not_before: OccurredAt | None = None,
    ) -> MessageLogPage:
        timeline = high_water is not None
        sequence = "seq + batch_size - batch_index - 1" if name == RUN_IDLE else "seq"
        parameters: list[object] = [json.dumps(_LOGICAL_NAME_ANCHORS[name])]
        if timeline:
            filters = f"AND {sequence} <= ? AND occurred_at >= ?"
            parameters.extend((high_water, -1.0 if not_before is None else not_before))
            if before is not None:
                compare = "<" if before.subposition is None else "<="
                filters += f" AND (occurred_at < ? OR (occurred_at = ? AND {sequence} {compare} ?))"
                parameters.extend(
                    (before.occurred_at, before.occurred_at, before.sequence)
                )
            order = "occurred_at DESC, seq DESC"
        else:
            compare = ">" if after_subposition is None else ">="
            filters = f"AND {sequence} {compare} ?"
            parameters.append(0 if after is None else after)
            order = "seq"
        # Comparators, expressions and order are closed fragments above.
        # Context, time and cursor values are all bound parameters.
        sql = " ".join(
            (
                "SELECT * FROM message_log WHERE name IN (SELECT value FROM json_each(?))",
                filters,
                "ORDER BY",
                order,
            )
        )
        cursor = await self._connection.execute(sql, parameters)
        result: list[PositionedMessage] = []
        step_cache: dict[MessageId, RetainedStepCapture] = {}
        try:
            async for raw in cursor:
                row = self._stored_row(raw)
                if not _may_hold_named_view(row, name) or _holds_retired_fact(row):
                    continue
                fact = await self._positioned_message(row, step_cache=step_cache)
                views = _named_views(name, row, fact)
                for position, schema, view in reversed(views) if timeline else views:
                    if (
                        before is not None
                        and before.subposition is not None
                        and (
                            view.meta.at == before.occurred_at
                            and position == before.sequence
                            and _view_index(view) >= before.subposition
                        )
                    ):
                        continue
                    if (
                        after_subposition is not None
                        and position == after
                        and _view_index(view) <= after_subposition
                    ):
                        continue
                    result.append((position, schema, view))
                    if len(result) == limit:
                        return tuple(result)
        finally:
            await cursor.close()
        return tuple(result)

    async def read_named_before_time(
        self,
        name: MessageName,
        *,
        high_water: LogPosition,
        before: MessageTimeKey | None,
        limit: int,
        not_before: OccurredAt | None = None,
    ) -> MessageLogPage:
        if not_before is not None and (
            isinstance(not_before, bool)
            or not isinstance(not_before, (int, float))
            or not isfinite(not_before)
            or not_before < 0
        ):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_time_bound",
                context=f"not_before={not_before!r}",
            )
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_page_limit",
                context=f"limit={limit!r}",
            )
        _require_page_limit(limit)
        if (
            isinstance(high_water, bool)
            or not isinstance(high_water, int)
            or high_water < 0
        ):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_high_water",
                context=f"high_water={high_water!r}",
            )
        if before is not None and not isinstance(before, MessageTimeKey):
            raise MessageLogValidationFailed(
                location="SQLiteMessageLog.read_named_before_time",
                reason="invalid_time_key",
                context=f"before={before!r}",
            )
        index = NAMED_TIME_INDEX
        # These fragments come from the closed storage schema. All read
        # parameters continue to be bound below.
        select = " ".join(
            (
                "SELECT * FROM message_log INDEXED BY",
                index,
                "WHERE name = ? AND ",
            )
        )
        async with self._operation("SQLiteMessageLog.read_named_before_time"):
            if name in _LOGICAL_NAME_ANCHORS:
                return await self._read_named_views(
                    name,
                    limit=limit,
                    high_water=high_water,
                    before=before,
                    not_before=not_before,
                )
            capability_cursor = await self._connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
                (index,),
            )
            capability = await capability_cursor.fetchone()
            await capability_cursor.close()
            if capability is None:
                raise MessageLogCapabilityUnavailable(
                    location="SQLiteMessageLog.read_named_before_time",
                    path=self._path,
                    capability="named_time_read",
                )
            lower = -1.0 if not_before is None else float(not_before)
            if before is None:
                sql = (
                    f"{select}occurred_at >= ? AND seq <= ? "
                    "ORDER BY occurred_at DESC, seq DESC LIMIT ?"
                )
                parameters: tuple[object, ...] = (name, lower, high_water, limit)
            else:
                sql = (
                    f"{select}occurred_at = ? AND seq < ? AND seq <= ? "
                    "AND occurred_at >= ? "
                    "UNION ALL "
                    f"{select}occurred_at < ? AND occurred_at >= ? "
                    "AND seq <= ? "
                    "ORDER BY occurred_at DESC, seq DESC LIMIT ?"
                )
                parameters = (
                    name,
                    before.occurred_at,
                    before.sequence,
                    high_water,
                    lower,
                    name,
                    before.occurred_at,
                    lower,
                    high_water,
                    limit,
                )
            cursor = await self._connection.execute(sql, parameters)
            raw_rows = await cursor.fetchall()
            await cursor.close()
            # Publication can advance the registry during a checkpoint.
            definitions = self._definitions.snapshot()
            page: list[PositionedMessage] = []
            for batch in batched(raw_rows, 32, strict=False):
                if page:
                    await checkpoint()
                page.extend(
                    await self._positioned_messages(batch, definitions=definitions)
                )
            return tuple(page)

    async def read_history(
        self,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageHistoryPage:
        _require_page_limit(limit)
        async with self._operation("SQLiteMessageLog.read_history"):
            cursor = await self._connection.execute(
                """
                SELECT * FROM message_log
                WHERE seq > ?
                ORDER BY seq
                LIMIT ?
                """,
                (after, limit + 1),
            )
            raw_rows = await cursor.fetchall()
            await cursor.close()
            decoded = tuple(
                decode_history_record(
                    self._stored_row(raw_row),
                    scope=self._scope,
                    owner_id=self._owner_id,
                )
                for raw_row in raw_rows
            )
            page = decoded[:limit]

            def beside_their_posts(
                connection: sqlite3.Connection,
            ) -> tuple[MessageHistoryRecord, ...]:
                rows = RowReader(
                    SQLiteRows(connection, after, owner_database=self._path)
                )
                return tuple(with_recorded_post(rows, record) for record in page)

            records = await run_on_connection_thread(
                self._connection, beside_their_posts
            )
            return MessageHistoryPage(
                records=records,
                next_after_position=(
                    records[-1].position if len(decoded) > limit else None
                ),
            )

    async def high_water(self) -> LogPosition:
        async with self._operation("SQLiteMessageLog.high_water"):
            return await run_on_connection_thread(
                self._connection,
                self._high_water_on,
            )

    async def close(self) -> None:
        """Join the retained connection release without cancelling its ownership."""

        close_path = self._path.resolve()
        with self._close_results_lock:
            if self._close_task is None:
                self._closing = True
                self._close_task = asyncio.create_task(
                    self._close_connection(),
                    name=f"message-log-close:{self._scope.value}:{self._owner_id}",
                )
                self._close_results.setdefault(close_path, set()).add(self._close_task)
                self._close_task.add_done_callback(
                    partial(self._observe_close_result, close_path)
                )
            close_task = self._close_task
        await asyncio.shield(close_task)

    @classmethod
    def _observe_close_result(cls, path: Path, task: asyncio.Task[None]) -> None:
        # A cancelled waiter can leave a failed result for a later close caller.
        if task.cancelled() or task.exception() is not None:
            return
        with cls._close_results_lock:
            results = cls._close_results.get(path)
            if results is not None:
                results.discard(task)
                if not results:
                    cls._close_results.pop(path)

    @classmethod
    async def await_pending_closes(cls, path: Path) -> None:
        """Confirm every retained release before a caller removes the store."""

        close_path = path.resolve()
        with cls._close_results_lock:
            results = tuple(cls._close_results.get(close_path, ()))
        current_loop = asyncio.get_running_loop()
        for task in results:
            if task.cancelled():
                raise MessageLogOperationFailed(
                    location="SQLiteMessageLog.await_pending_closes",
                    path=close_path,
                    reason="The retained connection release was cancelled",
                )
            if task.done():
                task.result()
            elif task.get_loop() is not current_loop:
                raise MessageLogOperationFailed(
                    location="SQLiteMessageLog.await_pending_closes",
                    path=close_path,
                    reason="The pending connection release belongs to another event loop",
                )
            else:
                await asyncio.shield(task)

    async def _close_connection(self) -> None:
        async with self._operation_lock:
            with translate_sqlite_errors(
                location="SQLiteMessageLog.close",
                path=self._path,
            ):
                await self._connection.close()
            self._closed = True
            self._closing = False

    async def _commit_with_retry_locked(
        self,
        command_id: CommandId,
        run: Callable[[sqlite3.Connection], _AttemptOutcome],
    ) -> AppendReceipt:
        """Retry a locked-database attempt; translate and raise anything else.

        `_attempt_commit_locked` raises the *raw* `sqlite3` exception
        (not yet translated) so this wrapper can classify it before any
        `MessageLogOperationFailed` is constructed. Only `sqlite3.
        OperationalError` is retried; every other `sqlite3.DatabaseError` is
        durable damage and is translated and raised on the first attempt with
        no backoff. A cancellation raised from the backoff sleep is not
        caught here and propagates unchanged.
        """

        attempt = 1
        while True:
            try:
                return await self._attempt_commit_locked(run)
            except sqlite3.OperationalError as error:
                if attempt >= _COMMIT_MAX_ATTEMPTS:
                    logger.warning(
                        "[MessageLog] commit retry exhausted; "
                        "path={!r} scope={!r} owner_id={!r} command_id={!r} "
                        "attempts={} error_type={} error={}",
                        str(self._path),
                        self._scope.value,
                        str(self._owner_id),
                        str(command_id),
                        attempt,
                        type(error).__name__,
                        str(error),
                    )
                    rolled_back = (
                        failure_to_try_again(error) is not None
                        and not self._connection.in_transaction
                    )
                    raise (
                        MessageLogCommitRolledBack
                        if rolled_back
                        else MessageLogOperationFailed
                    )(
                        location="SQLiteMessageLog.execute",
                        path=self._path,
                        reason=f"{type(error).__name__}: {error}",
                    ) from error
                delay = _commit_retry_delay_seconds(attempt)
                logger.warning(
                    "[MessageLog] commit retrying; "
                    "path={!r} scope={!r} owner_id={!r} command_id={!r} "
                    "attempt={}/{} wait_s={:.3f} error_type={} error={}",
                    str(self._path),
                    self._scope.value,
                    str(self._owner_id),
                    str(command_id),
                    attempt,
                    _COMMIT_MAX_ATTEMPTS,
                    delay,
                    type(error).__name__,
                    str(error),
                )
                await _sleep_before_commit_retry(delay)
                attempt += 1
            except sqlite3.DatabaseError as error:
                raise MessageLogOperationFailed(
                    location="SQLiteMessageLog.execute",
                    path=self._path,
                    reason=f"{type(error).__name__}: {error}",
                ) from error

    async def _attempt_commit_locked(
        self, run: Callable[[sqlite3.Connection], _AttemptOutcome]
    ) -> AppendReceipt:
        """Run exactly one commit attempt; raw driver failures are not translated.

        The caller (`_commit_with_retry_locked`) classifies raw
        `sqlite3` exceptions to decide whether to retry, so translation to
        `MessageLogOperationFailed` happens there, not here.

        The attempt crosses to the connection's thread twice. The first
        crossing runs the whole transaction up to, not including, COMMIT
        (`run`); the second is COMMIT. They are separate so
        a caller cancelled while the attempt runs still leaves nothing
        committed: the event loop cannot stop a function already running on
        the connection's thread, but the rollback it queues on cancellation
        runs on that same thread after the attempt returns, before any COMMIT
        could. A failure the attempt raised leaves its transaction open for
        the same queued rollback, so every failure, cancellation included,
        rolls back through one path, `shielded_rollback_after_failure`, and
        the rollback is still `aiosqlite.Connection.rollback`.
        """

        try:
            outcome = await run_on_connection_thread(self._connection, run)
        except BaseException as failure:
            await shielded_rollback_after_failure(self._connection, failure)
            raise
        if not outcome.commit_pending:
            return outcome.receipt
        try:
            await self._connection.commit()
        except BaseException as failure:
            await shielded_rollback_after_failure(self._connection, failure)
            raise
        return outcome.receipt

    def _write_tombstones_on(
        self,
        connection: sqlite3.Connection,
        tombstones: tuple[MessageTombstone, ...],
    ) -> None:
        for tombstone in tombstones:
            definition = self._definitions.resolve_current(tombstone.name)
            cursor = connection.execute(
                "UPDATE message_log SET name = ?, schema_version = ?, data_json = ? "
                "WHERE message_id = ? AND name = ?",
                (
                    tombstone.name,
                    definition.schema_version,
                    _encode_message_payload(
                        canonical_json(tombstone.data),
                        identity=(
                            f"path={self._path} message_id={tombstone.message_id!r} "
                            f"name={tombstone.name!r}"
                        ),
                    ),
                    tombstone.message_id,
                    tombstone.replaced_name,
                ),
            )
            rewritten = cursor.rowcount
            cursor.close()
            if rewritten != 1:
                raise _validation_failed(
                    reason="tombstone_target_absent",
                    context=(
                        f"path={self._path} message_id={tombstone.message_id!r} "
                        f"replaced_name={tombstone.replaced_name!r}"
                    ),
                )

    async def _truncate_wal_locked(self) -> None:
        """Copy every WAL frame into the database and truncate the WAL to zero."""

        with translate_sqlite_errors(
            location="SQLiteMessageLog.execute.wal_checkpoint", path=self._path
        ):
            cursor = await self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            row = await cursor.fetchone()
            await cursor.close()
            await self._connection.execute("PRAGMA secure_delete=OFF")
        if row is None or row[0] != 0:
            raise MessageLogOperationFailed(
                location="SQLiteMessageLog.execute.wal_checkpoint",
                path=self._path,
                reason=f"the WAL checkpoint did not complete; result={row!r}",
            )

    def _committed_messages_on(
        self,
        connection: sqlite3.Connection,
        rows: CommandRows,
        messages: tuple[Message, ...],
    ) -> dict[str, object]:
        """Write the rows; which Messages this batch repeats or names are committed.

        Both depend on what the store holds, which one read answers.
        """

        wanted = {
            str(message_id): None
            for message in messages
            for message_id in (
                message.meta.id,
                message.meta.reply_to,
                message.meta.caused_by,
            )
            if message_id is not None
        }
        committed = rows.write(wanted)
        self._add_projected_messages_on(connection, committed, wanted)
        return committed

    def _add_projected_messages_on(
        self,
        connection: sqlite3.Connection,
        committed_messages: dict[str, object],
        wanted_message_ids: Mapping[str, None],
    ) -> None:
        """Add the wanted Messages that are views of a committed one."""

        projected_targets = {
            MessageId(identity): slot
            for identity in wanted_message_ids
            if (slot := projected_slot(MessageId(identity))) is not None
        }
        if projected_targets:
            cursor = connection.execute(
                "SELECT * FROM message_log WHERE message_id IN "
                "(SELECT value FROM json_each(?))",
                (json.dumps(tuple({slot[0] for slot in projected_targets.values()})),),
            )
            try:
                anchors = {row.message_id: row for row in map(self._stored_row, cursor)}
            finally:
                cursor.close()
            for identity, (anchor, kind, ordinal) in projected_targets.items():
                stored = anchors.get(anchor)
                if stored is not None and _stored_projection_exists(
                    stored, kind, ordinal
                ):
                    committed_messages[identity] = stored.command_id

    def _high_water_on(self, connection: sqlite3.Connection) -> LogPosition:
        return self._high_water_from_row(_fetch_one(connection, HIGH_WATER_QUERY))

    def _high_water_from_row(
        self,
        raw_row: sqlite3.Row | tuple[object, ...] | None,
    ) -> LogPosition:
        if raw_row is None or not isinstance(raw_row[0], int):
            raise MessageLogDecodeFailed(
                path=self._path,
                scope=self._scope,
                position=LogPosition(0),
                message_id="<none>",
                name="<high_water>",
                actual_version=-1,
                supported_versions=(),
                actual_generation=CURRENT_MESSAGE_LOG_GENERATION,
                expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
                reason=f"SQLite returned no integer high-water row={raw_row!r}",
            )
        return LogPosition(raw_row[0])

    def _command_receipt_on(
        self,
        connection: sqlite3.Connection,
        *,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        raw_rows = _fetch_all(
            connection,
            """
            SELECT
                seq,
                command_id,
                command_fingerprint,
                batch_index,
                batch_size,
                message_id
            FROM message_log
            WHERE command_id = ?
            ORDER BY batch_index
            """,
            (command_id,),
        )
        return self._command_receipt_from_rows(command_id, raw_rows)

    def _command_receipt_from_rows(
        self,
        command_id: CommandId,
        raw_rows: tuple[sqlite3.Row | tuple[object, ...], ...],
    ) -> CommandCommitReceipt | None:
        if not raw_rows:
            return None
        try:
            rows = tuple(
                _CommandReceiptRow.model_validate(
                    {
                        "seq": raw_row[0],
                        "command_id": raw_row[1],
                        "command_fingerprint": raw_row[2],
                        "batch_index": raw_row[3],
                        "batch_size": raw_row[4],
                        "message_id": raw_row[5],
                    }
                )
                for raw_row in raw_rows
            )
            self._validate_command_receipt_rows(rows)
        except (ValidationError, ValueError, TypeError) as error:
            raise _validation_failed(
                reason="invalid_committed_command_receipt",
                context=(
                    f"path={self._path} command_id={command_id!r} "
                    f"error={type(error).__name__}: {error}"
                ),
            ) from error
        receipt = AppendReceipt(
            first_position=LogPosition(rows[0].seq),
            last_position=LogPosition(rows[-1].seq),
            message_ids=tuple(MessageId(row.message_id) for row in rows),
        )
        return CommandCommitReceipt(
            command_fingerprint=CommandFingerprint(rows[0].command_fingerprint),
            receipt=receipt,
        )

    def _validate_messages(
        self,
        messages: tuple[Message, ...],
        *,
        committed: Mapping[str, object],
    ) -> None:
        message_ids = tuple(message.meta.id for message in messages)
        if len(message_ids) != len(set(message_ids)):
            raise _validation_failed(
                reason="duplicate_message_id_in_batch",
                context=f"path={self._path} message_ids={message_ids!r}",
            )

        for message_id in message_ids:
            if message_id in committed:
                raise _validation_failed(
                    reason="message_id_already_committed",
                    context=(
                        f"path={self._path} message_id={message_id!r} "
                        f"stored_command_id={committed[message_id]!r}"
                    ),
                )

        earlier_in_batch: set[MessageId] = set()
        projected_targets: dict[MessageId, list[MessageId]] = {}
        for message in messages:
            for target in (message.meta.reply_to, message.meta.caused_by):
                if target is not None and (slot := projected_slot(target)) is not None:
                    projected_targets.setdefault(slot[0], []).append(target)
        for message in messages:
            try:
                if (
                    message.meta.name in EXIT_RECEIPT_FIELDS
                    or message.meta.id.startswith("p1:")
                ):
                    raise ValueError("A projected fact has no physical Message row")
                definition = self._definitions.resolve_current(message.meta.name)
                # The domain-command boundary validated this payload and hands
                # the validated Message down; the store asks only that it is
                # the current definition's payload model, not to validate it
                # again.
                require_closed_frozen_model_instance(
                    message.data,
                    model_type=definition.payload_model(),
                    location=(
                        f"SQLiteMessageLog.execute message_id={message.meta.id!r}"
                    ),
                )
            except (LookupError, ValueError, TypeError) as error:
                raise _validation_failed(
                    reason="invalid_message_definition_or_payload",
                    context=(
                        f"path={self._path} message_id={message.meta.id!r} "
                        f"message_name={message.meta.name!r} error={error}"
                    ),
                ) from error
            if definition.scope != self._scope:
                raise _validation_failed(
                    reason="message_scope_mismatch",
                    context=(
                        f"path={self._path} message_name={message.meta.name!r} "
                        f"message_scope={definition.scope!r} log_scope={self._scope!r}"
                    ),
                )
            self._validate_parent(
                relation=_MessageRelation.REPLY_TO,
                target=message.meta.reply_to,
                earlier_in_batch=earlier_in_batch,
                committed=committed,
                message_id=message.meta.id,
            )
            self._validate_parent(
                relation=_MessageRelation.CAUSED_BY,
                target=message.meta.caused_by,
                earlier_in_batch=earlier_in_batch,
                committed=committed,
                message_id=message.meta.id,
            )
            earlier_in_batch.add(message.meta.id)
            for target in projected_targets.get(message.meta.id, ()):
                if _in_batch_projection_exists(message, target):
                    earlier_in_batch.add(target)

    def _validate_parent(
        self,
        *,
        relation: _MessageRelation,
        target: MessageId | None,
        earlier_in_batch: set[MessageId],
        committed: Mapping[str, object],
        message_id: MessageId,
    ) -> None:
        if target is None or target in earlier_in_batch or target in committed:
            return
        raise _validation_failed(
            reason="relation_target_is_not_prior",
            context=(
                f"path={self._path} message_id={message_id!r} "
                f"relation={relation.value!r} target={target!r}"
            ),
        )

    def _insert_messages_on(
        self,
        connection: sqlite3.Connection,
        *,
        command_id: CommandId,
        command_name: CommandName,
        command_fingerprint: CommandFingerprint,
        messages: tuple[Message, ...],
    ) -> tuple[LogPosition, ...]:
        batch_size = len(messages)
        rows: list[tuple[object, ...]] = []
        for batch_index, message in enumerate(messages):
            definition = self._definitions.resolve_current(message.meta.name)
            data = message.data
            if isinstance(data, SyscallSucceeded) and data.value_ref is not None:
                # Publish before INSERT. If the process dies before COMMIT,
                # owner-open reconciliation can reclaim unpinned bytes.
                publish_result_body(
                    ContentAddressedResourceStore(
                        store_resources_root(self._path.parent)
                    ),
                    data,
                )
                payload_json = compacted_result_payload(data.model_dump(mode="json"))
            elif isinstance(data, InferencePromptRecorded):
                payload_json = store_prompt_sections_on(connection, data)
            else:
                payload_json = encode_message_payload(message)
            rows.append(
                (
                    command_id,
                    command_name,
                    command_fingerprint,
                    batch_index,
                    batch_size,
                    message.meta.id,
                    message.meta.name,
                    message.meta.source.model_dump_json(),
                    message.meta.at,
                    message.meta.reply_to,
                    message.meta.caused_by,
                    definition.schema_version,
                    _encode_message_payload(
                        payload_json,
                        identity=(
                            f"path={self._path} message_id={message.meta.id!r} "
                            f"name={message.meta.name!r} command_id={command_id!r}"
                        ),
                    ),
                )
            )
        # One INSERT names every row of a chunk, and SQLite gives the rows of
        # one statement consecutive `seq` values in order, so a chunk's
        # positions end at the rowid its insert reports last.
        positions: list[LogPosition] = []
        for places, values, count in bound_rows(connection, rows):
            cursor = connection.execute(
                _MESSAGE_INSERT_SQL.format(values=places), values
            )
            last_row_id = cursor.lastrowid
            cursor.close()
            if last_row_id is None:
                last_index = len(positions) + count - 1
                last_message = messages[last_index]
                schema_version = self._definitions.resolve_current(
                    last_message.meta.name
                ).schema_version
                raise MessageLogDecodeFailed(
                    path=self._path,
                    scope=self._scope,
                    position=LogPosition(0),
                    message_id=last_message.meta.id,
                    name=last_message.meta.name,
                    actual_version=schema_version,
                    supported_versions=tuple(range(1, schema_version + 1)),
                    actual_generation=CURRENT_MESSAGE_LOG_GENERATION,
                    expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
                    reason=(
                        "SQLite did not allocate seq; "
                        f"command_id={command_id!r} batch_index={last_index}"
                    ),
                )
            first_row_id = last_row_id - count + 1
            positions.extend(
                LogPosition(first_row_id + offset) for offset in range(count)
            )
        return tuple(positions)

    def _stored_row(self, raw_row: sqlite3.Row | tuple[object, ...]) -> StoredRow:
        return stored_row(raw_row, path=self._path, scope=self._scope)

    async def _validate_typed_history(self) -> None:
        """Reject incompatible retained payloads before the log becomes resident.

        Retained Messages never change, so a store that was checked under the
        same definitions is checked again only after the position it recorded.
        The configuration a Run fact names is not read: it is checked by what
        reads it, so one that an ended Run lost does not keep the log closed.
        """

        digest = definitions_digest(self._definitions.snapshot())
        after = await run_on_connection_thread(
            self._connection,
            partial(typed_checked_through_on, definitions_sha256=digest),
        )
        through = after
        cursor = await self._connection.execute(
            "SELECT seq, command_id, command_name, command_fingerprint, "
            "batch_index, batch_size, message_id, name, source, occurred_at, "
            "reply_to, caused_by, schema_version, data_json "
            "FROM message_log WHERE seq > ? ORDER BY seq",
            (int(after),),
        )
        step_cache: dict[MessageId, RetainedStepCapture] = {}
        try:
            async for raw_row in cursor:
                row = self._stored_row(raw_row)
                if self._has_current_plugin_definition(row) and not (
                    _holds_retired_fact(row)
                ):
                    await self._decode_message(
                        row,
                        configuration_cache=None,
                        step_cache=step_cache,
                    )
                    if len(step_cache) > 256:
                        step_cache.clear()
                else:
                    try:
                        decode_history_record(
                            row,
                            scope=self._scope,
                            owner_id=self._owner_id,
                        )
                    except (TypeError, ValueError) as error:
                        raise MessageLogDecodeFailed(
                            path=self._path,
                            scope=self._scope,
                            position=LogPosition(row.seq),
                            message_id=row.message_id,
                            name=row.name,
                            actual_version=row.schema_version,
                            supported_versions=(),
                            actual_generation=CURRENT_MESSAGE_LOG_GENERATION,
                            expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
                            reason=f"retained raw history envelope is invalid: {error}",
                        ) from error
                through = LogPosition(row.seq)
        finally:
            await cursor.close()
        if through != after:
            await run_on_connection_thread(
                self._connection,
                partial(
                    record_typed_checked_on,
                    definitions_sha256=digest,
                    position=through,
                ),
            )

    def _has_current_plugin_definition(self, row: StoredRow) -> bool:
        """Keep unbound Plugin history definition independent while validating it."""

        if not row.name.startswith("plugin."):
            return True
        try:
            name = parse_message_name(row.name)
        except (TypeError, ValueError):
            return True
        return bool(self._definitions.supported_versions(name))

    async def _decode_message(
        self,
        row: StoredRow,
        *,
        definitions: MessageDefinitionRegistry | None = None,
        configuration_cache: dict[str, ResolvedContext] | None,
        step_cache: dict[MessageId, RetainedStepCapture],
    ) -> Message:
        """One retained Message; without a cache its configuration stays unread."""

        decode = partial(
            decode_stored_message,
            row,
            path=self._path,
            scope=self._scope,
            definitions=self._definitions if definitions is None else definitions,
            owner_database=self._owner_database,
        )
        if row.name == STEP_EXIT_RECORDED:
            return await run_on_connection_thread(
                self._connection,
                lambda connection: decode(
                    step_exit=lambda stored: hydrate_step_exit(
                        connection,
                        stored,
                        position=row.seq,
                        identity=MessageId(row.message_id),
                        cache=step_cache,
                    )
                ),
            )
        if row.name == INFERENCE_PROMPT_RECORDED:
            return await run_on_connection_thread(
                self._connection,
                lambda connection: decode(
                    prompt_sections=partial(hydrate_prompt_sections_on, connection)
                ),
            )
        if row.name == SYSCALL_SUCCEEDED and '"value_ref":' in row.data_json:
            return await anyio.to_thread.run_sync(decode)
        if row.name not in RUN_CONFIGURATION_MESSAGE_NAMES:
            return decode()
        if configuration_cache is None:
            return decode(
                run_configuration=lambda reference: UnreadRunConfiguration.named(
                    reference.sha256, reference.size
                )
            )
        return await run_on_connection_thread(
            self._connection,
            lambda connection: decode(
                run_configuration=partial(
                    _run_configuration_on, connection, configuration_cache
                ),
            ),
        )

    async def _positioned_message(
        self,
        row: StoredRow,
        *,
        definitions: MessageDefinitionRegistry | None = None,
        configuration_cache: dict[str, ResolvedContext] | None = None,
        step_cache: dict[MessageId, RetainedStepCapture] | None = None,
    ) -> PositionedMessage:
        return (
            LogPosition(row.seq),
            SchemaVersion(row.schema_version),
            await self._decode_message(
                row,
                definitions=definitions,
                configuration_cache={}
                if configuration_cache is None
                else configuration_cache,
                step_cache={} if step_cache is None else step_cache,
            ),
        )

    async def _positioned_messages(
        self,
        raw_rows: Iterable[sqlite3.Row | tuple[object, ...]],
        *,
        definitions: MessageDefinitionRegistry | None = None,
    ) -> MessageLogPage:
        configuration_cache: dict[str, ResolvedContext] = {}
        step_cache: dict[MessageId, RetainedStepCapture] = {}
        page: list[PositionedMessage] = []
        for raw_row in raw_rows:
            row = self._stored_row(raw_row)
            if _holds_retired_fact(row):
                continue
            page.append(
                await self._positioned_message(
                    row,
                    definitions=definitions,
                    configuration_cache=configuration_cache,
                    step_cache=step_cache,
                )
            )
        return tuple(page)

    def _validate_command_receipt_rows(
        self,
        rows: tuple[_CommandReceiptRow, ...],
    ) -> None:
        first = rows[0]
        expected_indices = tuple(range(first.batch_size))
        actual_indices = tuple(row.batch_index for row in rows)
        expected_positions = tuple(range(first.seq, first.seq + first.batch_size))
        actual_positions = tuple(row.seq for row in rows)
        if (
            len(rows) != first.batch_size
            or actual_indices != expected_indices
            or actual_positions != expected_positions
            or any(row.batch_size != first.batch_size for row in rows)
            or any(row.command_id != first.command_id for row in rows)
            or any(row.command_fingerprint != first.command_fingerprint for row in rows)
        ):
            raise ValueError(
                "SQLiteMessageLog._validate_command_receipt_rows: committed "
                "Command framing is invalid; "
                f"path={self._path} command_id={first.command_id!r} "
                f"batch_size={first.batch_size} indices={actual_indices!r} "
                f"positions={actual_positions!r}"
            )


type _SQLParameters = tuple[object, ...] | Mapping[str, object]


def _fetch_one(
    connection: sqlite3.Connection,
    sql: str,
    parameters: _SQLParameters = (),
) -> sqlite3.Row | tuple[object, ...] | None:
    cursor = connection.execute(sql, parameters)
    try:
        return cursor.fetchone()
    finally:
        cursor.close()


def _fetch_all(
    connection: sqlite3.Connection,
    sql: str,
    parameters: _SQLParameters = (),
) -> tuple[sqlite3.Row | tuple[object, ...], ...]:
    cursor = connection.execute(sql, parameters)
    try:
        return tuple(cursor.fetchall())
    finally:
        cursor.close()


# The position of the latest fact, then the receipt of one Command if there is one.
_COMMAND_START_SQL: Final[str] = """
SELECT
    (SELECT COALESCE(MAX(seq), 0) FROM message_log),
    r.seq, r.command_id, r.command_fingerprint, r.batch_index, r.batch_size,
    r.message_id
FROM (SELECT 1) LEFT JOIN message_log AS r ON r.command_id = ?
ORDER BY r.batch_index
"""
_MESSAGE_INSERT_SQL: Final[str] = """
INSERT INTO message_log (
    command_id, command_name, command_fingerprint,
    batch_index, batch_size,
    message_id, name, source, occurred_at, reply_to, caused_by,
    schema_version, data_json
) VALUES {values}
"""


def _validation_failed(*, reason: str, context: str) -> MessageLogValidationFailed:
    return MessageLogValidationFailed(
        location="SQLiteMessageLog.execute",
        reason=reason,
        context=context,
    )


# STEP-OUTPUT-007 (a-step-output-is-stored-once). SQLite refuses a value above
# SQLITE_LIMIT_LENGTH -- the standard 1e9 bytes -- with the text "string or
# blob too big", which names no record, no field and no store. The repository
# has no raise site for that text because it does not produce it: the driver
# does, and `_commit_with_retry_locked` relays it verbatim. A run that
# hit the ceiling was therefore diagnosable only by opening the 5.34 GB store
# it produced. This bound sits far below the ceiling so a value growing out of
# control is refused while it is still describable, by a fact that says which
# record it was.
#
# Measured in characters rather than bytes deliberately. UTF-8 encodes each
# character as at least one byte, so a value over this character count is over
# the same byte count too, and the check does not have to encode a very large
# string a second time to ask its size.
_MAX_STORED_VALUE_CHARACTERS = 64 * 1024 * 1024


def _require_storable_value(encoded: str, *, field: str, identity: str) -> str:
    if len(encoded) > _MAX_STORED_VALUE_CHARACTERS:
        raise _validation_failed(
            reason="stored_value_too_large",
            context=(
                f"field={field} {identity} characters={len(encoded)} "
                f"limit={_MAX_STORED_VALUE_CHARACTERS}"
            ),
        )
    return encoded


def _encode_message_payload(payload: str, *, identity: str) -> bytes:
    checked = _require_storable_value(
        payload, field="message_log.data_json", identity=identity
    )
    return encode_payload_bytes(checked)


async def _shielded_remove_owned_reservation(
    path: Path,
    reservation: StoreIdentity,
    failure: BaseException,
) -> None:
    try:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(
                remove_owned_reservation,
                path,
                reservation,
            )
    except OSError as cleanup_error:
        failure.add_note(
            "Exclusive MessageLog reservation cleanup also failed; "
            f"path={str(path)!r} "
            f"cleanup_error={type(cleanup_error).__name__}: {cleanup_error}"
        )


def _require_fingerprint(fingerprint: CommandFingerprint) -> None:
    if not is_command_fingerprint(fingerprint):
        raise _validation_failed(
            reason="invalid_command_fingerprint",
            context=f"fingerprint={fingerprint!r}",
        )


def _require_page_limit(limit: int) -> None:
    if limit < 1:
        raise MessageLogValidationFailed(
            location="SQLiteMessageLog.read",
            reason="invalid_page_limit",
            context=f"limit={limit}",
        )


def _run_configuration_on(
    connection: sqlite3.Connection,
    cache: dict[str, ResolvedContext],
    reference: RunConfigurationRef,
) -> ResolvedContext:
    """The configuration a logged Run names, from the rows of its Context."""

    if reference.sha256 not in cache:
        rows = RowReader(SQLiteRows(connection, LogPosition(0)))
        cache[reference.sha256] = kept_configuration(rows, reference)
    return cache[reference.sha256]


def _holds_retired_fact(row: StoredRow) -> bool:
    """Whether a row states only a retired mechanism, so only raw history reads it."""

    return may_be_retired_fact(row.name) and is_retired_fact(
        row.name, json.loads(row.data_json)
    )


def _physical_message_id(message_id: MessageId) -> MessageId:
    slot = projected_slot(message_id)
    return slot[0] if slot is not None else message_id


def _requested_message(
    message_id: MessageId, row: StoredRow, fact: PositionedMessage
) -> PositionedMessage | None:
    slot = projected_slot(message_id)
    if slot is None:
        return fact
    _, kind, ordinal = slot
    if kind == "context_change":
        notice = context_change_slot(fact[2], ordinal)
        return None if notice is None else _positioned_view(fact[0], notice)
    if ordinal != 0:
        return None
    if kind == "handle_ready":
        readiness = terminal_readiness(fact[2])
        return None if readiness is None else _positioned_view(fact[0], readiness)
    if kind == "idle":
        return _positioned_idle(row, fact)
    for name, field in EXIT_RECEIPT_FIELDS.items():
        if field == kind:
            return _positioned_exit_view(name, row, fact)
    return None


def _positioned_exit_view(
    name: MessageName, row: StoredRow, fact: PositionedMessage
) -> PositionedMessage | None:
    if name == RUN_IDLE:
        return _positioned_idle(row, fact)
    view = step_exit_receipt(fact[2], name)
    return None if view is None else _positioned_view(fact[0], view)


__all__ = [
    "CURRENT_MESSAGE_LOG_GENERATION",
    "MessageLogStoreAlreadyExists",
    "SQLiteMessageLog",
]
