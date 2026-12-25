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
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from enum import StrEnum, unique
from functools import partial
from hashlib import sha256
from itertools import batched
from math import isfinite
from pathlib import Path
from typing import ClassVar, Final

import aiosqlite
import anyio
import anyio.to_thread
from anyio.lowlevel import checkpoint
from loguru import logger
from perdura.abi.json import is_string_object_dict
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.app.receipt_buckets import ReceiptBuckets
from perdura.app.receipt_work_history import (
    ReceiptWorkHistory,
    receipt_work_facts,
    receipt_work_names,
)
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.persistence.message_log.store_publication import (
    MessageLogStoreAlreadyExists,
    StoreIdentity,
    publish_owned_reservation,
    remove_owned_reservation,
    require_owned_reservation,
    reserve_store_exclusively,
)
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.change_views import (
    context_change_slot,
    context_change_views,
)
from perdura.kernel.context.current_state import (
    CONTEXT_HISTORY_KINDS,
    CONTEXT_HISTORY_PARTITIONS,
    assemble_context_state,
)
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptRecorded,
)
from perdura.kernel.context.message_migrations import (
    context_message_version,
    is_retired_fact,
    may_be_retired_fact,
)
from perdura.kernel.context.partitions.legacy_execution import (
    CONTEXT_STEP,
    CONTEXT_STEP_PROMPT,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.context.work.messages import (
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
)
from perdura.kernel.context.work.models import WorkCancelled, WorkCompleted
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.messaging.actor_current_state import (
    ActorCurrentStateMaterialization,
    ActorStateCommitPlan,
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStatePartitionDescriptor,
    digest_partition_descriptors,
)
from perdura.kernel.messaging.actor_state_partitions import (
    ActorStatePartition,
    accepts_partition_catalog,
)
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
from perdura.kernel.messaging.message_log import (
    ActorCurrentStateInvalid,
    AppendReceipt,
    CommandCommitReceipt,
    CommandIdReuseDetected,
    ConcurrentWriterDetected,
    MessageLogCapabilityUnavailable,
    MessageLogClosed,
    MessageLogDecodeFailed,
    MessageLogOperationFailed,
    MessageLogPage,
    MessageLogValidationFailed,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.kernel.messaging.projected_identity import projected_slot
from perdura.kernel.messaging.row_commands import CommittedCommand
from perdura.kernel.messaging.rows import RowStore, Transaction
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.resource.errors import ResourceCorrupt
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
    requested_step_prompt,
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

from .codec import (
    RUN_CONFIGURATION_MESSAGE_NAMES,
    StoredRow,
    canonical_json,
    decode_history_record,
    decode_stored_message,
    encode_message_payload,
    stored_row,
)
from .current_state_record import (
    HIGH_WATER_QUERY,
    read_current_state_on,
)
from .history_check import record_typed_checked_on, typed_checked_through_on
from .message_index import message_index_row, write_message_index_on
from .object_rows import SQLiteRows
from .operation import (
    run_on_connection_thread,
    shielded_close_after_failure,
    shielded_rollback_after_failure,
    translate_sqlite_errors,
)
from .payload_bytes import encode_payload_bytes
from .prompt_reference import referencing_payload
from .prompt_sections import hydrate_prompt_sections_on, store_prompt_sections_on
from .receipt_work import (
    ReceiptBucketUpdate,
    changed_receipt_buckets,
    read_receipt_buckets_on,
    read_receipt_work_on,
    rebuild_receipt_buckets,
    write_receipt_buckets_on,
    write_receipt_work_on,
)
from .record_payload import pack_record_payload, unpack_record_payload
from .result_blobs import RESULT_BODY_PARTITIONS
from .result_bodies import compacted_result_payload, publish_result_body
from .run_configuration import read_run_configuration
from .schema import (
    CURRENT_MESSAGE_LOG_GENERATION,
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

# `commit_batch` retries only a locked-database condition (`sqlite3.
# OperationalError`), and only this many total attempts. This bound is a fixed
# contract (spec: a-transient-write-failure-is-retried), not a runtime-tunable
# setting: it is deliberately not a constructor parameter, config field, or
# environment variable. Every other `sqlite3.DatabaseError` (IntegrityError, a
# malformed disk image, ...) is durable damage and is never retried.
_COMMIT_BATCH_MAX_ATTEMPTS: Final[int] = 3
_COMMIT_BATCH_RETRY_BASE_SECONDS: Final[float] = 0.1
_COMMIT_BATCH_RETRY_MULTIPLIER: Final[float] = 2.0
_COMMIT_BATCH_RETRY_CAP_SECONDS: Final[float] = 0.5

# Jitter only needs to decorrelate retrying Jobs, not resist prediction, but
# `random.Random`'s default MT19937 instance is still the wrong tool to reach
# for: `random.SystemRandom` draws from `os.urandom` and is not flagged by the
# static gate's `S311` rule, so no `noqa` is needed to bypass it.
_COMMIT_BATCH_RETRY_JITTER = random.SystemRandom()


def _commit_batch_retry_delay_seconds(completed_attempt: int) -> float:
    """Bounded exponential backoff with full jitter for one failed attempt.

    `completed_attempt` is the 1-indexed attempt that just failed. Jitter is
    full (`uniform(0, capped)`) so several Jobs contending on the same store
    do not re-collide in lockstep.
    """

    raw_delay = _COMMIT_BATCH_RETRY_BASE_SECONDS * (
        _COMMIT_BATCH_RETRY_MULTIPLIER ** max(0, completed_attempt - 1)
    )
    capped_delay = min(_COMMIT_BATCH_RETRY_CAP_SECONDS, raw_delay)
    return _COMMIT_BATCH_RETRY_JITTER.uniform(0.0, capped_delay)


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
    receipt_work: ReceiptWorkHistory | None = None
    receipt_buckets: ReceiptBucketUpdate = ReceiptBucketUpdate()


class _StoredCommitFacts(BaseModel):
    """What the commit attempt's one read found, before any check looked at it.

    Each field is raw stored data; the attempt checks each where its check
    has always run, so the order of refusals does not depend on this read.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt_rows: tuple[tuple[object, ...], ...]
    high_water: object
    root_row: tuple[object, ...] | None
    descriptor_rows: tuple[tuple[object, ...], ...]
    committed_messages: tuple[tuple[str, object], ...]
    existing_record_keys: frozenset[tuple[str, str]]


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
        owner_id: ActorStateOwnerId,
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
        self._receipt_position = LogPosition(0)
        self._receipt_work = ReceiptWorkHistory()
        self._receipt_buckets = ReceiptBuckets()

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
    def owner_id(self) -> ActorStateOwnerId:
        return self._owner_id

    @classmethod
    async def open(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: ActorStateOwnerId,
        validate_history: bool = True,
        existing_only: bool = False,
    ) -> SQLiteMessageLog:
        """Open an exact current store, optionally refusing absent storage."""

        message_log, _ = await cls._open(
            path,
            definitions=definitions,
            scope=scope,
            owner_id=owner_id,
            validate_history=validate_history,
            existing_only=existing_only,
            retain_state=False,
        )
        return message_log

    @classmethod
    async def open_with_state(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: ActorStateOwnerId,
        validate_history: bool = True,
    ) -> tuple[SQLiteMessageLog, ActorCurrentStateMaterialization]:
        """Return the validated materialization used to admit the writable owner."""

        message_log, materialization = await cls._open(
            path,
            definitions=definitions,
            scope=scope,
            owner_id=owner_id,
            validate_history=validate_history,
            existing_only=False,
            retain_state=True,
        )
        if materialization is None:
            try:
                materialization = await message_log.read_current_state()
            except BaseException as failure:
                await shielded_close_after_failure(message_log._connection, failure)
                raise
        return message_log, materialization

    @classmethod
    async def _open(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: ActorStateOwnerId,
        validate_history: bool,
        existing_only: bool,
        retain_state: bool,
    ) -> tuple[SQLiteMessageLog, ActorCurrentStateMaterialization | None]:
        if not isinstance(definitions, EffectiveMessageDefinitionRegistry):
            raise DefinitionRegistryNotClosedError(
                "SQLiteMessageLog.open: expected the closed stable effective "
                "MessageDefinition resolver before filesystem access; "
                f"path={str(path)!r} scope={scope.value!r}"
            )
        resolved_path = path.parent.resolve() / path.name
        if not existing_only and not resolved_path.exists():
            try:
                message_log = await cls.create_exclusive(
                    resolved_path,
                    definitions=definitions,
                    scope=scope,
                    owner_id=owner_id,
                )
                return message_log, None
            except MessageLogStoreAlreadyExists:
                pass
            except MessageLogOperationFailed as error:
                raise MessageLogOperationFailed(
                    location="SQLiteMessageLog.open",
                    path=resolved_path,
                    reason=error.reason,
                ) from error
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
            materialization = await message_log._admit_owner()
            # Receipts of a store of rows are summed from its rows.
            keeps_receipt_totals = materialization is not None
            if not retain_state:
                materialization = None
            with translate_sqlite_errors(
                location="SQLiteMessageLog.open",
                path=resolved_path,
            ):
                await initialize_auxiliary_storage(connection, path=resolved_path)
            if keeps_receipt_totals:
                await message_log.rebuild_receipt_work_if_needed()
        except BaseException as failure:
            await shielded_close_after_failure(connection, failure)
            raise
        return message_log, materialization

    @classmethod
    async def create_exclusive(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: ActorStateOwnerId,
        initial_plan: ActorStateInitialPlan | None = None,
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
        starts = (initial_plan is not None) + (first_rows is not None)
        if starts != (scope is MessageScope.CONTEXT):
            raise ValueError(
                "A Context store starts with its provisioned state, "
                "an Instance store empty"
            )
        if initial_plan is not None and (
            initial_plan.scope is not scope or initial_plan.owner_id != owner_id
        ):
            raise ValueError("Initial store plan must name its exact scope and owner")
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
                    plan=initial_plan,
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
        owner_id: ActorStateOwnerId,
        validate_history: bool = True,
        owner_database: Path | None = None,
    ) -> SQLiteMessageLog:
        """Open one coherent live snapshot without exposing a write path.

        Recovery may defer typed-history validation until current state has
        installed the exact definitions pinned by that state.
        """

        log, _ = await cls._open_read_only(
            path,
            definitions=definitions,
            scope=scope,
            owner_id=owner_id,
            validate_history=validate_history,
            owner_database=owner_database,
        )
        return log

    @classmethod
    async def open_read_only_with_state(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: ActorStateOwnerId,
        validate_history: bool = True,
        owner_database: Path | None = None,
    ) -> tuple[SQLiteMessageLog, ActorCurrentStateMaterialization]:
        """Return the same validated materialization used to admit the snapshot."""

        log, materialization = await cls._open_read_only(
            path,
            definitions=definitions,
            scope=scope,
            owner_id=owner_id,
            validate_history=validate_history,
            owner_database=owner_database,
        )
        if materialization is None:
            await log.close()
            raise ValueError(f"A store of rows has no root to read; path={path}")
        return log, materialization

    async def _admit_owner(self) -> ActorCurrentStateMaterialization | None:
        """Refuse a store of another owner.

        Of a Context store this checks every current record; history records
        are not read. An Instance store's rows are checked by what holds them.
        """

        stored_scope = await run_on_connection_thread(self._connection, stored_scope_on)
        if stored_scope is not self._scope:
            raise ActorCurrentStateInvalid(
                path=self._path,
                scope=self._scope,
                reason=f"the store belongs to another scope; stored={stored_scope!r}",
            )
        if self._scope is MessageScope.INSTANCE:
            return None
        row_owner = await run_on_connection_thread(self._connection, row_owner_on)
        if row_owner is not None:
            if row_owner != self._owner_id:
                raise ActorCurrentStateInvalid(
                    path=self._path,
                    scope=self._scope,
                    reason=(
                        "the store belongs to another Context; "
                        f"requested={self._owner_id!r} stored={row_owner!r}"
                    ),
                )
            return None
        materialization = await self.read_current_state()
        root = materialization.root
        if root is None or root.owner_id != self._owner_id:
            raise ActorCurrentStateInvalid(
                path=self._path,
                scope=self._scope,
                reason=(
                    "opened root owner does not match requested Actor; "
                    f"requested_owner={self._owner_id!r} "
                    f"stored_owner={None if root is None else root.owner_id!r}"
                ),
            )
        return materialization

    @classmethod
    async def _open_read_only(
        cls,
        path: Path,
        *,
        definitions: EffectiveMessageDefinitionRegistry,
        scope: MessageScope,
        owner_id: ActorStateOwnerId,
        validate_history: bool,
        owner_database: Path | None,
    ) -> tuple[SQLiteMessageLog, ActorCurrentStateMaterialization | None]:
        if not isinstance(definitions, EffectiveMessageDefinitionRegistry):
            raise DefinitionRegistryNotClosedError(
                "SQLiteMessageLog.open_read_only: expected the closed stable "
                "effective MessageDefinition resolver; "
                f"path={str(path)!r} scope={scope.value!r}"
            )
        resolved_path = path.parent.resolve() / path.name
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
            return message_log, await message_log._admit_owner()
        except BaseException as failure:
            if connection is not None:
                await shielded_close_after_failure(connection, failure)
            raise

    async def read_receipt_work(
        self, through: LogPosition
    ) -> ReceiptWorkHistory | None:
        async with self._locked("SQLiteMessageLog.read_receipt_work"):
            return self._receipt_work if self._receipt_position <= through else None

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

    async def read_receipt_buckets(self, through: LogPosition) -> ReceiptBuckets | None:
        async with self._locked("SQLiteMessageLog.read_receipt_buckets"):
            return self._receipt_buckets if self._receipt_position <= through else None

    async def rebuild_receipt_work_if_needed(self) -> None:
        if self._scope is not MessageScope.CONTEXT:
            raise ValueError("Receipt metadata belongs to a Context store")
        async with self._operation("SQLiteMessageLog.rebuild_receipt_work_if_needed"):

            def inputs(
                connection: sqlite3.Connection,
            ) -> tuple[
                LogPosition,
                tuple[LogPosition, ReceiptWorkHistory] | None,
                ReceiptBuckets,
            ]:
                high_water = self._high_water_on(connection)
                held = read_receipt_work_on(connection)
                if held is None:
                    return high_water, None, ReceiptBuckets()
                step_position, buckets = read_receipt_buckets_on(connection)
                count = connection.execute(
                    "SELECT count(*), max(ordinal) FROM actor_state_record "
                    "WHERE partition = ? AND record_key >= ? AND record_key < ?",
                    (
                        CONTEXT_STEP.partition.value,
                        f"{CONTEXT_STEP.kind}\0",
                        f"{CONTEXT_STEP.kind}\x01",
                    ),
                ).fetchone()
                if buckets.settled_count != count[0]:
                    live = connection.execute(
                        "SELECT payload_json FROM actor_state_record "
                        "WHERE partition = ? AND ordinal = ?",
                        (CONTEXT_STEP.partition.value, count[1]),
                    ).fetchone()
                    if live is not None and (
                        json.loads(unpack_record_payload(live[0])).get("terminal_at")
                        is not None
                    ):
                        live = None
                    if live is None or buckets.settled_count != count[0] - 1:
                        return high_water, None, ReceiptBuckets()
                return high_water, (max(held[0], step_position), held[1]), buckets

            high_water, held, kept = await run_on_connection_thread(
                self._connection, inputs
            )
            if held is not None:
                self._receipt_position, self._receipt_work = held
                self._receipt_buckets = kept
                return
        if high_water == 0:
            return
        state = assemble_context_state(await self.read_complete_state())
        if state.log_position != high_water:
            raise ConcurrentWriterDetected(
                expected_position=state.log_position, actual_position=high_water
            )
        buckets = rebuild_receipt_buckets(state)
        facts = []
        for name in receipt_work_names():
            before = None
            while True:
                page = await self.read_named_before_time(
                    name,
                    high_water=high_water,
                    before=before,
                    not_before=None,
                    limit=256,
                )
                facts.extend(
                    fact
                    for position, _, message in page
                    for fact in receipt_work_facts(position, message)
                )
                if len(page) < 256:
                    break
                position, _, message = page[-1]
                before = MessageTimeKey(occurred_at=message.meta.at, sequence=position)
        facts.sort(key=lambda fact: fact[0])
        history = ReceiptWorkHistory().with_facts(facts)
        async with self._operation("SQLiteMessageLog.rebuild_receipt_work_if_needed"):

            def publish(connection: sqlite3.Connection) -> None:
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    if self._high_water_on(connection) != high_water:
                        raise ConcurrentWriterDetected(
                            expected_position=high_water,
                            actual_position=self._high_water_on(connection),
                        )
                    connection.execute("DROP TABLE IF EXISTS receipt_step")
                    write_receipt_buckets_on(connection, high_water, buckets)
                    write_receipt_work_on(connection, high_water, history)

            await run_on_connection_thread(self._connection, publish)
            self._receipt_position = high_water
            self._receipt_work = history
            self._receipt_buckets = buckets.applied_to(ReceiptBuckets())

    async def validate_typed_history(self) -> None:
        """Validate every retained Message against the installed registry."""

        await self._validate_typed_history()

    async def commit_batch(
        self,
        *,
        command_id: CommandId,
        command_name: CommandName,
        command_fingerprint: CommandFingerprint,
        messages: tuple[Message, ...],
        state_plan: ActorStateCommitPlan,
        tombstones: tuple[MessageTombstone, ...] = (),
        next_state: BaseModel | None = None,
    ) -> AppendReceipt:
        """Atomically commit one Message batch and its bounded current-state delta.

        `tombstones` rewrite committed Messages in the same transaction with
        `secure_delete` on, and the WAL is truncated after the commit, so the
        replaced content survives in no freed page and no WAL frame.
        """

        _require_fingerprint(command_fingerprint)
        async with self._locked("SQLiteMessageLog.commit_batch"):
            receipt_buckets = (
                changed_receipt_buckets(next_state, state_plan, self._receipt_buckets)
                if isinstance(next_state, ContextState)
                else ReceiptBucketUpdate()
            )
            receipt = await self._commit_with_retry_locked(
                command_id,
                partial(
                    self._attempt_on_connection,
                    command_id=command_id,
                    command_name=command_name,
                    command_fingerprint=command_fingerprint,
                    messages=messages,
                    state_plan=state_plan,
                    tombstones=tombstones,
                    receipt_buckets=receipt_buckets,
                ),
            )
            if tombstones:
                await self._truncate_wal_locked()
            return receipt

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
            prior = self._prior_receipt_on(connection, command, fingerprint)
            if prior is not None:
                connection.rollback()
                return _AttemptOutcome(receipt=prior, commit_pending=False)
            start = self._high_water_on(connection)
            tx = run(SQLiteRows(connection, LogPosition(start + 1)), start)
            positions = self._append_facts_on(connection, command, fingerprint, tx)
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

    def _prior_receipt_on(
        self,
        connection: sqlite3.Connection,
        command: Command,
        fingerprint: CommandFingerprint,
    ) -> AppendReceipt | None:
        prior = self._command_receipt_on(connection, command_id=command.command_id)
        if prior is None:
            return None
        if prior.command_fingerprint != fingerprint:
            raise CommandIdReuseDetected(
                command_id=command.command_id,
                command_name=command.name,
                stored_fingerprint=prior.command_fingerprint,
                requested_fingerprint=fingerprint,
            )
        return prior.receipt

    def _append_facts_on(
        self,
        connection: sqlite3.Connection,
        command: Command,
        fingerprint: CommandFingerprint,
        tx: Transaction,
    ) -> tuple[LogPosition, ...]:
        """Append the facts of one Command at the positions it was told."""

        messages = tuple(tx.facts)
        if tx.tombstones:
            connection.execute("PRAGMA secure_delete=ON")
        committed = self._committed_messages_on(connection, messages)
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
            return read(SQLiteRows(connection, position), position)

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
            configuration_cache: dict[str, tuple[ResolvedContext, int]] = {}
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
            records = decoded[:limit]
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

    async def read_current_state(self) -> ActorCurrentStateMaterialization:
        """Read and validate current state, without the records of history.

        A Context store leaves its history partitions unread; their
        descriptors are still checked against the root.
        """

        return await self._read_state(
            "SQLiteMessageLog.read_current_state", self._current_state_on
        )

    async def read_complete_state(self) -> ActorCurrentStateMaterialization:
        """Read and validate current state with every record of its history."""

        return await self._read_state(
            "SQLiteMessageLog.read_complete_state", self._complete_state_on
        )

    async def read_decision_state(self) -> ActorCurrentStateMaterialization:
        """Read current state with its history, but only the held Messages.

        A Context owner decides its Commands on this: every partition but the
        Messages is whole, and of the Messages only those its current view
        holds are read (`perdura.kernel.context.held_messages`).
        """

        return await self._read_state(
            "SQLiteMessageLog.read_decision_state", self._decision_state_on
        )

    async def _read_state(
        self,
        location: str,
        read: Callable[[sqlite3.Connection], ActorCurrentStateMaterialization],
    ) -> ActorCurrentStateMaterialization:
        async with self._operation(location):
            try:
                return await run_on_connection_thread(self._connection, read)
            except (ValidationError, ValueError, ResourceCorrupt) as error:
                raise ActorCurrentStateInvalid(
                    path=self._path,
                    scope=self._scope,
                    reason=f"{type(error).__name__}: {error}",
                ) from error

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
                if attempt >= _COMMIT_BATCH_MAX_ATTEMPTS:
                    logger.warning(
                        "[MessageLog] commit_batch retry exhausted; "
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
                    raise MessageLogOperationFailed(
                        location="SQLiteMessageLog.commit_batch",
                        path=self._path,
                        reason=f"{type(error).__name__}: {error}",
                    ) from error
                delay = _commit_batch_retry_delay_seconds(attempt)
                logger.warning(
                    "[MessageLog] commit_batch retrying; "
                    "path={!r} scope={!r} owner_id={!r} command_id={!r} "
                    "attempt={}/{} wait_s={:.3f} error_type={} error={}",
                    str(self._path),
                    self._scope.value,
                    str(self._owner_id),
                    str(command_id),
                    attempt,
                    _COMMIT_BATCH_MAX_ATTEMPTS,
                    delay,
                    type(error).__name__,
                    str(error),
                )
                await _sleep_before_commit_retry(delay)
                attempt += 1
            except sqlite3.DatabaseError as error:
                raise MessageLogOperationFailed(
                    location="SQLiteMessageLog.commit_batch",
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
        receipt_buckets = outcome.receipt_buckets
        if (
            outcome.receipt_work is not None
            or receipt_buckets.rows
            or receipt_buckets.replace
        ):
            self._receipt_position = outcome.receipt.last_position
        if receipt_buckets.rows or receipt_buckets.replace:
            self._receipt_buckets = receipt_buckets.applied_to(self._receipt_buckets)
        if outcome.receipt_work is not None:
            self._receipt_work = outcome.receipt_work
        return outcome.receipt

    def _attempt_on_connection(
        self,
        connection: sqlite3.Connection,
        *,
        command_id: CommandId,
        command_name: CommandName,
        command_fingerprint: CommandFingerprint,
        messages: tuple[Message, ...],
        state_plan: ActorStateCommitPlan,
        tombstones: tuple[MessageTombstone, ...],
        receipt_buckets: ReceiptBucketUpdate,
    ) -> _AttemptOutcome:
        """The whole commit transaction but its COMMIT, on the connection's thread.

        Every check and write runs here in one crossing, in the order the
        refusals are specified. A failure propagates with the transaction
        still open, for the caller's rollback; an idempotent replay rolls back
        here and returns the stored receipt.

        `sqlite3` releases the GIL around every statement it steps, and under
        contention each release waits about one switch interval, so the
        attempt runs a fixed set of statements whatever the batch carries:
        one read of everything the checks need (`_read_commit_facts_on`), then
        one statement per kind of write.
        """

        if tombstones:
            connection.execute("PRAGMA secure_delete=ON")
        connection.execute("BEGIN IMMEDIATE")
        facts = self._read_commit_facts_on(
            connection,
            command_id=command_id,
            messages=messages,
            state_plan=state_plan,
        )
        prior = self._command_receipt_from_rows(command_id, facts.receipt_rows)
        if prior is not None:
            if prior.command_fingerprint != command_fingerprint:
                raise CommandIdReuseDetected(
                    command_id=command_id,
                    command_name=command_name,
                    stored_fingerprint=prior.command_fingerprint,
                    requested_fingerprint=command_fingerprint,
                )
            connection.rollback()
            return _AttemptOutcome(receipt=prior.receipt, commit_pending=False)

        actual_position = self._high_water_from_row((facts.high_water,))
        self._validate_state_plan(
            state_plan=state_plan,
            actual_position=actual_position,
            message_count=len(messages),
        )
        if not messages:
            raise _validation_failed(
                reason="empty_message_batch",
                context=f"path={self._path} command_id={command_id!r}",
            )
        self._validate_messages(messages, committed=dict(facts.committed_messages))
        positions = self._insert_messages_on(
            connection,
            command_id=command_id,
            command_name=command_name,
            command_fingerprint=command_fingerprint,
            messages=messages,
        )
        self._apply_state_plan_on(
            connection,
            state_plan,
            facts,
            prompt_requests=_prompt_request_positions(messages, positions),
        )
        receipt_work = None
        if self._scope is MessageScope.CONTEXT:
            self._write_work_terminals_on(connection, positions, messages)
            work_facts = tuple(
                fact
                for position, message in zip(positions, messages, strict=True)
                for fact in receipt_work_facts(position, message)
            )
            if work_facts:
                receipt_work = self._receipt_work.with_facts(work_facts)
                write_receipt_work_on(connection, positions[-1], receipt_work)
            write_receipt_buckets_on(connection, positions[-1], receipt_buckets)
        self._write_tombstones_on(connection, tombstones)
        return _AttemptOutcome(
            receipt=AppendReceipt(
                first_position=positions[0],
                last_position=positions[-1],
                message_ids=tuple(message.meta.id for message in messages),
            ),
            commit_pending=True,
            receipt_work=receipt_work,
            receipt_buckets=receipt_buckets,
        )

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
            location="SQLiteMessageLog.commit_batch.wal_checkpoint", path=self._path
        ):
            cursor = await self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            row = await cursor.fetchone()
            await cursor.close()
            await self._connection.execute("PRAGMA secure_delete=OFF")
        if row is None or row[0] != 0:
            raise MessageLogOperationFailed(
                location="SQLiteMessageLog.commit_batch.wal_checkpoint",
                path=self._path,
                reason=f"the WAL checkpoint did not complete; result={row!r}",
            )

    def _read_commit_facts_on(
        self,
        connection: sqlite3.Connection,
        *,
        command_id: CommandId,
        messages: tuple[Message, ...],
        state_plan: ActorStateCommitPlan,
    ) -> _StoredCommitFacts:
        """Read, in one statement, every stored fact the attempt's checks use.

        Nothing is checked here: each fact is checked where its check always
        ran, so a batch that breaks several rules is refused for the same one.
        """

        wanted_message_ids = {
            str(message_id): None
            for message in messages
            for message_id in (
                message.meta.id,
                message.meta.reply_to,
                message.meta.caused_by,
            )
            if message_id is not None
        }
        wanted_record_keys = [
            [delta.partition.value, str(record_key)]
            for delta in state_plan.partition_deltas
            for record_key in (
                *(record.record_key for record in delta.upserts),
                *delta.deletes,
            )
        ]
        raw_row = _fetch_one(
            connection,
            _COMMIT_FACTS_QUERY,
            {
                "command_id": command_id,
                "message_ids": json.dumps(list(wanted_message_ids)),
                "record_keys": json.dumps(wanted_record_keys),
            },
        )
        if raw_row is None:
            raise ValueError(
                "SQLiteMessageLog._read_commit_facts_on: an aggregate read "
                f"returned no row; path={self._path}"
            )
        committed_messages = dict(json.loads(_json_text(raw_row[4])))
        self._add_projected_messages_on(
            connection, committed_messages, wanted_message_ids
        )
        root_json = raw_row[2]
        return _StoredCommitFacts(
            receipt_rows=tuple(
                tuple(row) for row in json.loads(_json_text(raw_row[0]))
            ),
            high_water=raw_row[1],
            root_row=(
                None if root_json is None else tuple(json.loads(_json_text(root_json)))
            ),
            descriptor_rows=tuple(
                tuple(row) for row in json.loads(_json_text(raw_row[3]))
            ),
            committed_messages=tuple(committed_messages.items()),
            existing_record_keys=frozenset(
                (str(partition), str(record_key))
                for partition, record_key in json.loads(_json_text(raw_row[5]))
            ),
        )

    def _committed_messages_on(
        self, connection: sqlite3.Connection, messages: tuple[Message, ...]
    ) -> dict[str, object]:
        """Which Messages this batch repeats or names are already committed."""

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
        committed: dict[str, object] = {
            str(row[0]): row[1]
            for row in _fetch_all(
                connection,
                "SELECT message_id, command_id FROM message_log WHERE message_id IN "
                "(SELECT value FROM json_each(?))",
                (json.dumps(list(wanted)),),
            )
        }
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

    def _validate_state_plan(
        self,
        *,
        state_plan: ActorStateCommitPlan,
        actual_position: LogPosition,
        message_count: int,
    ) -> None:
        if state_plan.scope is not self._scope:
            raise _validation_failed(
                reason="actor_state_scope_mismatch",
                context=(
                    f"path={self._path} log_scope={self._scope.value!r} "
                    f"state_scope={state_plan.scope.value!r}"
                ),
            )
        if state_plan.owner_id != self._owner_id:
            raise _validation_failed(
                reason="actor_state_owner_mismatch",
                context=(
                    f"path={self._path} log_owner={self._owner_id!r} "
                    f"state_owner={state_plan.owner_id!r}"
                ),
            )
        if actual_position != state_plan.expected_position:
            raise ConcurrentWriterDetected(
                expected_position=state_plan.expected_position,
                actual_position=actual_position,
            )
        expected_resulting_position = LogPosition(actual_position + message_count)
        if state_plan.resulting_position != expected_resulting_position:
            raise _validation_failed(
                reason="actor_state_resulting_position_mismatch",
                context=(
                    f"path={self._path} actual_position={actual_position} "
                    f"message_count={message_count} "
                    f"planned_position={state_plan.resulting_position} "
                    f"expected_position={expected_resulting_position}"
                ),
            )

    def _apply_state_plan_on(
        self,
        connection: sqlite3.Connection,
        state_plan: ActorStateCommitPlan,
        facts: _StoredCommitFacts,
        *,
        prompt_requests: Mapping[str, LogPosition],
    ) -> None:
        root_row = facts.root_row
        if root_row is None:
            if state_plan.expected_position != LogPosition(0):
                raise _validation_failed(
                    reason="actor_state_root_missing",
                    context=(
                        f"path={self._path} "
                        f"expected_position={state_plan.expected_position}"
                    ),
                )
        if root_row is not None and (
            root_row[0] != state_plan.scope.value
            or root_row[1] != str(state_plan.owner_id)
            or root_row[2] != int(state_plan.expected_position)
        ):
            raise _validation_failed(
                reason="actor_state_root_identity_or_position_mismatch",
                context=(
                    f"path={self._path} stored_root={root_row!r} "
                    f"planned_scope={state_plan.scope.value!r} "
                    f"planned_owner={state_plan.owner_id!r} "
                    f"planned_position={state_plan.expected_position}"
                ),
            )

        stored_descriptors = tuple(
            ActorStatePartitionDescriptor.model_validate(
                {
                    "partition": row[0],
                    "record_count": row[1],
                    "last_changed_position": row[2],
                }
            )
            for row in facts.descriptor_rows
        )
        resulting_position = int(state_plan.resulting_position)
        partition_rows: list[tuple[object, ...]] = []
        deleted_keys: list[list[str]] = []
        record_rows: list[tuple[object, ...]] = []
        moved_rows: list[tuple[object, ...]] = []
        indexed_messages: list[tuple[object, ...]] = []
        unindexed_messages: list[str] = []
        for delta in state_plan.partition_deltas:
            partition = delta.partition.value
            if delta.partition is ActorStatePartition.CONTEXT_MESSAGE:
                indexed_messages.extend(
                    message_index_row(
                        record.ordinal,
                        str(record.record_key),
                        str(record.payload_json),
                    )
                    for record in delta.upserts
                )
                unindexed_messages.extend(str(key) for key in delta.deletes)
            partition_rows.append((partition, delta.record_count, resulting_position))
            deleted_keys.extend(
                [partition, str(record_key)] for record_key in delta.deletes
            )
            if delta.moves and delta.partition is ActorStatePartition.CONTEXT_MESSAGE:
                raise ValueError("A message record keeps its ordinal")
            moved_rows.extend(
                (move.ordinal, partition, str(move.record_key)) for move in delta.moves
            )
            for record in delta.upserts:
                payload_json = str(record.payload_json)
                payload_digest = str(record.payload_sha256)
                if (
                    delta.partition in RESULT_BODY_PARTITIONS
                    and '"value_ref":' in payload_json
                ):
                    operation_payload: object = json.loads(payload_json)
                    if (
                        is_string_object_dict(operation_payload)
                        and operation_payload.get("value_ref") is not None
                    ):
                        payload_json = compacted_result_payload(operation_payload)
                        payload_digest = sha256(
                            payload_json.encode("utf-8")
                        ).hexdigest()
                request_position = (
                    prompt_requests.get(str(record.record_key))
                    if delta.partition is CONTEXT_STEP_PROMPT.partition
                    else None
                )
                if request_position is not None:
                    referenced = referencing_payload(
                        connection,
                        seq=int(request_position),
                        body=payload_json,
                        digest=payload_digest,
                    )
                    if referenced is not None:
                        payload_json = referenced
                        payload_digest = sha256(
                            payload_json.encode("utf-8")
                        ).hexdigest()
                record_rows.append(
                    (
                        partition,
                        str(record.record_key),
                        record.ordinal,
                        pack_record_payload(
                            _require_storable_value(
                                payload_json,
                                field="actor_state_record.payload_json",
                                identity=(
                                    f"path={self._path} "
                                    f"partition={partition!r} "
                                    f"record_key={record.record_key!r}"
                                ),
                            ),
                        ),
                        payload_digest,
                        resulting_position,
                    )
                )
        # Partitions first: a record row references its partition's row.
        _execute_rows_on(connection, _PARTITION_UPSERT_SQL, partition_rows)
        if deleted_keys:
            connection.execute(_RECORD_DELETE_SQL, (json.dumps(deleted_keys),))
        _execute_rows_on(connection, _RECORD_UPSERT_SQL, record_rows)
        if moved_rows:
            connection.executemany(
                "UPDATE actor_state_record SET ordinal = ? "
                "WHERE partition = ? AND record_key = ?",
                moved_rows,
            )
        if indexed_messages or unindexed_messages:
            write_message_index_on(connection, indexed_messages, unindexed_messages)

        # What this delta's own writes did to the partition, not a recount
        # of it: the stored descriptor count, plus the upserted keys that were
        # not already there, minus the deleted keys that were. The commit read
        # found which keys exist inside this same write transaction, and a
        # delta never repeats a key or both upserts and deletes one, so this
        # is exactly what the writes' row counts would say.
        stored_counts = {
            descriptor.partition: descriptor.record_count
            for descriptor in stored_descriptors
        }
        for delta in state_plan.partition_deltas:
            partition = delta.partition.value
            stored_count = stored_counts.get(delta.partition, 0)
            appended_keys = sum(
                (partition, str(record.record_key)) not in facts.existing_record_keys
                for record in delta.upserts
            )
            removed_keys = sum(
                (partition, str(record_key)) in facts.existing_record_keys
                for record_key in delta.deletes
            )
            applied_count = stored_count + appended_keys - removed_keys
            if applied_count != delta.record_count:
                raise _validation_failed(
                    reason="actor_state_record_count_mismatch",
                    context=(
                        f"path={self._path} partition={partition!r} "
                        f"expected_count={delta.record_count} "
                        f"actual_count={applied_count} "
                        f"stored_count={stored_count} "
                        f"appended_keys={appended_keys} "
                        f"removed_keys={removed_keys}"
                    ),
                )
        # The descriptors the upsert above left: the stored ones, with each
        # changed partition's row replaced by the one this plan wrote.
        resulting_descriptors = {
            descriptor.partition: descriptor for descriptor in stored_descriptors
        }
        for delta in state_plan.partition_deltas:
            resulting_descriptors[delta.partition] = ActorStatePartitionDescriptor(
                partition=delta.partition,
                record_count=delta.record_count,
                last_changed_position=state_plan.resulting_position,
            )
        descriptors = tuple(
            sorted(
                resulting_descriptors.values(),
                key=lambda descriptor: descriptor.partition.value,
            )
        )
        actual_partitions = tuple(item.partition for item in descriptors)
        if not accepts_partition_catalog(
            actual_partitions, state_plan.required_partitions
        ):
            raise _validation_failed(
                reason="actor_state_partition_catalog_mismatch",
                context=(
                    f"path={self._path} "
                    f"expected={[item.value for item in state_plan.required_partitions]!r} "
                    f"actual={[item.value for item in actual_partitions]!r}"
                ),
            )
        root_digest = digest_partition_descriptors(descriptors)
        connection.execute(
            """
            INSERT INTO actor_state_root (
                singleton, scope, owner_id, position, root_sha256
            ) VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(singleton) DO UPDATE SET
                scope = excluded.scope,
                owner_id = excluded.owner_id,
                position = excluded.position,
                root_sha256 = excluded.root_sha256
            """,
            (
                state_plan.scope.value,
                str(state_plan.owner_id),
                resulting_position,
                str(root_digest),
            ),
        )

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

    def _current_state_on(
        self,
        connection: sqlite3.Connection,
    ) -> ActorCurrentStateMaterialization:
        return read_current_state_on(
            connection,
            path=self._path,
            scope=self._scope,
            owner_database=self._owner_database,
            omitted_partitions=CONTEXT_HISTORY_PARTITIONS,
            unread_kinds=CONTEXT_HISTORY_KINDS,
            held_messages=True,
        )

    def _decision_state_on(
        self,
        connection: sqlite3.Connection,
    ) -> ActorCurrentStateMaterialization:
        return read_current_state_on(
            connection,
            path=self._path,
            scope=self._scope,
            owner_database=self._owner_database,
            held_messages=True,
        )

    def _complete_state_on(
        self,
        connection: sqlite3.Connection,
    ) -> ActorCurrentStateMaterialization:
        return read_current_state_on(
            connection,
            path=self._path,
            scope=self._scope,
            owner_database=self._owner_database,
        )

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
                        f"SQLiteMessageLog.commit_batch message_id={message.meta.id!r}"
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
        for chunk in _row_chunks_on(connection, rows):
            cursor = connection.execute(
                _MESSAGE_INSERT_SQL.format(values=_values_placeholders(chunk)),
                _flattened(chunk),
            )
            last_row_id = cursor.lastrowid
            cursor.close()
            if last_row_id is None:
                last_index = len(positions) + len(chunk) - 1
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
            first_row_id = last_row_id - len(chunk) + 1
            positions.extend(
                LogPosition(first_row_id + offset) for offset in range(len(chunk))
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
        configuration_cache: dict[str, tuple[ResolvedContext, int]] | None,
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
                    read_run_configuration,
                    connection,
                    command_tail=row.seq + row.batch_size - row.batch_index - 1,
                    cache=configuration_cache,
                ),
            ),
        )

    async def _positioned_message(
        self,
        row: StoredRow,
        *,
        definitions: MessageDefinitionRegistry | None = None,
        configuration_cache: dict[str, tuple[ResolvedContext, int]] | None = None,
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
        configuration_cache: dict[str, tuple[ResolvedContext, int]] = {}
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


# Everything a commit attempt checks against the store, read as one row so the
# attempt steps one statement for it, whatever the batch or the Job holds:
# the Command's stored receipt rows, the high water, the state root, the
# partition descriptors, which wanted Message ids are already committed (with
# the Command that committed each), and which wanted record keys exist.
# JSON cannot hold a BLOB, and no column this adapter writes is one, so a BLOB
# -- only a damaged store holds one -- reads as null and fails the check an
# unexpected value fails, instead of failing the read itself.
_COMMIT_FACTS_QUERY: Final[str] = """
SELECT
    (
        SELECT json_group_array(
            json_array(
                CASE WHEN typeof(seq) = 'blob' THEN NULL ELSE seq END,
                CASE WHEN typeof(command_id) = 'blob' THEN NULL ELSE command_id END,
                CASE WHEN typeof(command_fingerprint) = 'blob' THEN NULL ELSE command_fingerprint END,
                CASE WHEN typeof(batch_index) = 'blob' THEN NULL ELSE batch_index END,
                CASE WHEN typeof(batch_size) = 'blob' THEN NULL ELSE batch_size END,
                CASE WHEN typeof(message_id) = 'blob' THEN NULL ELSE message_id END
            )
            ORDER BY batch_index
        )
        FROM message_log
        WHERE command_id = :command_id
    ),
    (SELECT COALESCE(MAX(seq), 0) FROM message_log),
    (
        SELECT json_array(
            CASE WHEN typeof(scope) = 'blob' THEN NULL ELSE scope END,
            CASE WHEN typeof(owner_id) = 'blob' THEN NULL ELSE owner_id END,
            CASE WHEN typeof(position) = 'blob' THEN NULL ELSE position END
        )
        FROM actor_state_root
        WHERE singleton = 1
    ),
    (
        SELECT json_group_array(
            json_array(
                CASE WHEN typeof(partition) = 'blob' THEN NULL ELSE partition END,
                CASE WHEN typeof(record_count) = 'blob' THEN NULL ELSE record_count END,
                CASE WHEN typeof(last_changed_position) = 'blob' THEN NULL ELSE last_changed_position END
            )
            ORDER BY partition
        )
        FROM actor_state_partition
    ),
    (
        SELECT json_group_array(
            json_array(
                stored.message_id,
                CASE WHEN typeof(stored.command_id) = 'blob'
                    THEN NULL ELSE stored.command_id END
            )
        )
        FROM json_each(:message_ids) AS wanted
        JOIN message_log AS stored ON stored.message_id = wanted.value
    ),
    (
        SELECT json_group_array(json_array(stored.partition, stored.record_key))
        FROM json_each(:record_keys) AS wanted
        JOIN actor_state_record AS stored
            ON stored.partition = json_extract(wanted.value, '$[0]')
            AND stored.record_key = json_extract(wanted.value, '$[1]')
    )
"""

_MESSAGE_INSERT_SQL: Final[str] = """
INSERT INTO message_log (
    command_id, command_name, command_fingerprint,
    batch_index, batch_size,
    message_id, name, source, occurred_at, reply_to, caused_by,
    schema_version, data_json
) VALUES {values}
"""

_PARTITION_UPSERT_SQL: Final[str] = """
INSERT INTO actor_state_partition (
    partition, record_count, last_changed_position
) VALUES {values}
ON CONFLICT(partition) DO UPDATE SET
    record_count = excluded.record_count,
    last_changed_position = excluded.last_changed_position
"""

_RECORD_UPSERT_SQL: Final[str] = """
INSERT INTO actor_state_record (
    partition, record_key, ordinal, payload_json,
    payload_sha256, last_changed_position
) VALUES {values}
ON CONFLICT(partition, record_key) DO UPDATE SET
    ordinal = excluded.ordinal,
    payload_json = excluded.payload_json,
    payload_sha256 = excluded.payload_sha256,
    last_changed_position = excluded.last_changed_position
"""

_RECORD_DELETE_SQL: Final[str] = """
DELETE FROM actor_state_record
WHERE (partition, record_key) IN (
    SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]')
    FROM json_each(?)
)
"""


def _prompt_request_positions(
    messages: tuple[Message, ...], positions: Sequence[LogPosition]
) -> dict[str, LogPosition]:
    """Where each Step's decision request, which carries its prompt, was logged."""

    return {
        str(CONTEXT_STEP_PROMPT.key(str(prompt.step_id))): position
        for message, position in zip(messages, positions, strict=True)
        if (prompt := requested_step_prompt(message)) is not None
    }


def _json_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(
            "SQLiteMessageLog: a JSON aggregate returned a non-text value; "
            f"value={value!r}"
        )
    return value


def _row_chunks_on(
    connection: sqlite3.Connection,
    rows: list[tuple[object, ...]],
) -> Iterator[tuple[tuple[object, ...], ...]]:
    """Split equal-width rows into as few statements as bound values allow.

    Values are bound, not inlined, so every value keeps its exact type; one
    statement binds at most the connection's variable limit, which only a
    batch far larger than any Command's reaches.
    """

    if not rows:
        return iter(())
    variable_limit = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    return batched(rows, max(1, variable_limit // len(rows[0])), strict=False)


def _values_placeholders(chunk: tuple[tuple[object, ...], ...]) -> str:
    row = "(" + ", ".join("?" for _ in chunk[0]) + ")"
    return ", ".join(row for _ in chunk)


def _flattened(chunk: tuple[tuple[object, ...], ...]) -> tuple[object, ...]:
    return tuple(value for row in chunk for value in row)


def _execute_rows_on(
    connection: sqlite3.Connection,
    template: str,
    rows: list[tuple[object, ...]],
) -> None:
    for chunk in _row_chunks_on(connection, rows):
        connection.execute(
            template.format(values=_values_placeholders(chunk)),
            _flattened(chunk),
        )


def _validation_failed(*, reason: str, context: str) -> MessageLogValidationFailed:
    return MessageLogValidationFailed(
        location="SQLiteMessageLog.commit_batch",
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
