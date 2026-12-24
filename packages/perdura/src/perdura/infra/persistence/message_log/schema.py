"""Exact SQLite schema and per-generation structural validation for MessageLog."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path

import aiosqlite
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.kernel.messaging.actor_current_state import (
    ActorStateInitialPlan,
    ActorStateOwnerId,
    ActorStatePartitionDescriptor,
    digest_partition_descriptors,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from perdura.kernel.messaging.rows import CONTEXT_ROW_KIND, RowStore
from perdura.primitive.identities import LogPosition

from .format_identity import PERSISTENCE_FORMAT_ID, PERSISTENCE_FORMAT_REVISION
from .history_check import (
    HISTORY_CHECK_TABLE,
    HISTORY_CHECK_TABLE_SQL,
    record_rows_checked_on,
    rows_checked_through_on,
)
from .message_index import (
    MESSAGE_CHANNEL_TABLE,
    MESSAGE_CHANNEL_TABLE_SQL,
    MESSAGE_INDEX_INDEX_SQL,
    MESSAGE_INDEX_TABLE,
    MESSAGE_INDEX_TABLE_SQL,
    message_index_row,
    write_message_index_on,
)
from .object_rows import OBJECT_SCHEMA_SQL, OBJECT_TABLES, SQLiteRows
from .operation import run_on_connection_thread, shielded_rollback_after_failure
from .prompt_sections import PROMPT_SECTION_TABLE, PROMPT_SECTION_TABLE_SQL
from .receipt_work import (
    RECEIPT_BUCKET_TABLE,
    RECEIPT_BUCKET_TABLE_SQL,
    RECEIPT_WORK_TABLE,
    RECEIPT_WORK_TABLE_SQL,
    write_receipt_work_on,
)
from .record_payload import pack_record_payload
from .work_terminal import (
    WORK_TERMINAL_INDEX,
    WORK_TERMINAL_INDEX_SQL,
    WORK_TERMINAL_TABLE,
    WORK_TERMINAL_TABLE_SQL,
)

CURRENT_MESSAGE_LOG_GENERATION = PERSISTENCE_FORMAT_REVISION

TABLE_SQL = """
CREATE TABLE message_log (
    seq INTEGER PRIMARY KEY,
    command_id TEXT NOT NULL,
    command_name TEXT NOT NULL,
    command_fingerprint TEXT NOT NULL
        CHECK (
            length(command_fingerprint) = 64
            AND command_fingerprint NOT GLOB '*[^0-9a-f]*'
        ),
    batch_index INTEGER NOT NULL,
    batch_size INTEGER NOT NULL CHECK (batch_size >= 1),
    message_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    source TEXT NOT NULL,
    occurred_at REAL NOT NULL CHECK (occurred_at >= 0),
    reply_to TEXT,
    caused_by TEXT,
    schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
    data_json BLOB NOT NULL CHECK (typeof(data_json) = 'blob'),
    CHECK (batch_index >= 0 AND batch_index < batch_size),
    UNIQUE (command_id, batch_index)
)
"""

ACTOR_STATE_ROOT_TABLE_SQL = """
CREATE TABLE actor_state_root (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    scope TEXT NOT NULL CHECK (scope IN ('instance', 'context')),
    owner_id TEXT NOT NULL CHECK (length(owner_id) >= 1),
    position INTEGER NOT NULL CHECK (position >= 0),
    root_sha256 TEXT NOT NULL
        CHECK (
            length(root_sha256) = 64
            AND root_sha256 NOT GLOB '*[^0-9a-f]*'
        )
)
"""

ACTOR_STATE_PARTITION_TABLE_SQL = """
CREATE TABLE actor_state_partition (
    partition TEXT PRIMARY KEY CHECK (length(partition) >= 1),
    record_count INTEGER NOT NULL CHECK (record_count >= 0),
    last_changed_position INTEGER NOT NULL CHECK (last_changed_position >= 0)
)
"""

ACTOR_STATE_RECORD_TABLE_SQL = """
CREATE TABLE actor_state_record (
    partition TEXT NOT NULL CHECK (length(partition) >= 1),
    record_key TEXT NOT NULL CHECK (length(record_key) >= 1),
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    payload_json TEXT NOT NULL CHECK (length(payload_json) >= 2),
    payload_sha256 TEXT NOT NULL
        CHECK (
            length(payload_sha256) = 64
            AND payload_sha256 NOT GLOB '*[^0-9a-f]*'
        ),
    last_changed_position INTEGER NOT NULL CHECK (last_changed_position >= 0),
    PRIMARY KEY (partition, record_key),
    FOREIGN KEY (partition) REFERENCES actor_state_partition(partition)
)
"""

INDEX_SQL = {
    "idx_message_log_name_seq": (
        "CREATE INDEX idx_message_log_name_seq ON message_log (name, seq)"
    ),
    "idx_message_log_reply_to": (
        "CREATE INDEX idx_message_log_reply_to ON message_log (reply_to)"
    ),
    "idx_message_log_caused_by": (
        "CREATE INDEX idx_message_log_caused_by ON message_log (caused_by)"
    ),
}

NAMED_TIME_INDEX = "idx_message_log_name_time_seq"
AUXILIARY_INDEX_SQL = {
    NAMED_TIME_INDEX: (
        "CREATE INDEX idx_message_log_name_time_seq "
        "ON message_log (name, occurred_at DESC, seq DESC)"
    ),
}

EXPECTED_COLUMNS = (
    "seq",
    "command_id",
    "command_name",
    "command_fingerprint",
    "batch_index",
    "batch_size",
    "message_id",
    "name",
    "source",
    "occurred_at",
    "reply_to",
    "caused_by",
    "schema_version",
    "data_json",
)

_RELEASED_TABLES = (
    "actor_state_partition",
    "actor_state_record",
    "actor_state_root",
    "message_log",
)
CURRENT_EXPECTED_TABLES = (*_RELEASED_TABLES, *OBJECT_TABLES)
# A store of rows holds its objects and its log, next to derived tables.
ROW_TABLES = ("message_log", *OBJECT_TABLES)
# The current revision is this table set. A raw file that carries the current
# user_version and an older table layout is not this revision. The upgrade
# creates the object tables, and validates the copy once it has.
_EXPECTED_TABLES_BY_GENERATION: dict[int, tuple[str, ...]] = {
    **dict.fromkeys(range(1, CURRENT_MESSAGE_LOG_GENERATION), _RELEASED_TABLES),
    CURRENT_MESSAGE_LOG_GENERATION: CURRENT_EXPECTED_TABLES,
}


async def initialize_store(
    connection: aiosqlite.Connection,
    *,
    owner_id: ActorStateOwnerId,
    plan: ActorStateInitialPlan | None,
    first_rows: Callable[[RowStore], object] | None,
    path: Path,
) -> None:
    """Write an empty Instance store, or a Context store with its first objects."""

    await connection.execute("BEGIN IMMEDIATE")
    try:
        await connection.execute(TABLE_SQL)
        for statement in OBJECT_SCHEMA_SQL.values():
            await connection.execute(statement)
        if plan is not None:
            await connection.execute(ACTOR_STATE_ROOT_TABLE_SQL)
            await connection.execute(ACTOR_STATE_PARTITION_TABLE_SQL)
            await connection.execute(ACTOR_STATE_RECORD_TABLE_SQL)
        if plan is not None or first_rows is not None:
            await connection.execute(RECEIPT_WORK_TABLE_SQL)
            await connection.execute(RECEIPT_BUCKET_TABLE_SQL)
            await connection.execute(PROMPT_SECTION_TABLE_SQL)
            await connection.execute(WORK_TERMINAL_TABLE_SQL)
            await connection.execute(WORK_TERMINAL_INDEX_SQL)
            await connection.execute(MESSAGE_CHANNEL_TABLE_SQL)
            await connection.execute(MESSAGE_INDEX_TABLE_SQL)
            for statement in MESSAGE_INDEX_INDEX_SQL.values():
                await connection.execute(statement)
        await connection.execute(HISTORY_CHECK_TABLE_SQL)
        for statement in (*INDEX_SQL.values(), *AUXILIARY_INDEX_SQL.values()):
            await connection.execute(statement)
        await run_on_connection_thread(
            connection,
            partial(
                _validate_message_log_schema,
                path=path,
                generation=CURRENT_MESSAGE_LOG_GENERATION,
            ),
        )
        if plan is not None:
            await _initialize_actor_state(connection, plan)
        if first_rows is not None:
            await run_on_connection_thread(
                connection, partial(_write_first_rows, first_rows, owner_id)
            )
        if plan is not None or first_rows is not None:
            await run_on_connection_thread(
                connection,
                partial(
                    write_receipt_work_on,
                    position=LogPosition(0),
                    history=ReceiptWorkHistory(),
                ),
            )
        await connection.execute(
            f"PRAGMA user_version = {CURRENT_MESSAGE_LOG_GENERATION}"
        )
        await connection.execute(f"PRAGMA application_id = {PERSISTENCE_FORMAT_ID}")
        await connection.commit()
    except BaseException as failure:
        await shielded_rollback_after_failure(connection, failure)
        raise


async def initialize_auxiliary_storage(
    connection: aiosqlite.Connection,
    *,
    path: Path,
) -> None:
    await connection.execute("BEGIN IMMEDIATE")
    try:
        await run_on_connection_thread(
            connection,
            partial(
                _validate_store_on_connection,
                path=path,
                generation=CURRENT_MESSAGE_LOG_GENERATION,
            ),
        )
        for name, statement in AUXILIARY_INDEX_SQL.items():
            cursor = await connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name = ?",
                (name,),
            )
            existing = await cursor.fetchone()
            await cursor.close()
            if existing is None:
                await connection.execute(statement)
        await connection.execute(
            HISTORY_CHECK_TABLE_SQL.replace(
                "CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1
            )
        )
        scope = await run_on_connection_thread(connection, stored_scope_on)
        if scope is MessageScope.CONTEXT:
            async with connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = ?",
                (RECEIPT_BUCKET_TABLE,),
            ) as cursor:
                had_buckets = await cursor.fetchone() is not None
            for statement in (
                RECEIPT_WORK_TABLE_SQL,
                RECEIPT_BUCKET_TABLE_SQL,
                PROMPT_SECTION_TABLE_SQL,
            ):
                await connection.execute(
                    statement.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)
                )
            if not had_buckets:
                # A missing bucket table also loses evidence that may
                # have no settled Step, such as a scheduled shell span.
                await connection.execute("DELETE FROM receipt_work")
        await run_on_connection_thread(
            connection,
            partial(
                _validate_message_log_schema,
                path=path,
                generation=CURRENT_MESSAGE_LOG_GENERATION,
            ),
        )
        # The rows were checked above, inside this write transaction.
        await run_on_connection_thread(connection, _record_rows_checked)
        await connection.commit()
    except BaseException as failure:
        await shielded_rollback_after_failure(connection, failure)
        raise


def _record_rows_checked(connection: sqlite3.Connection) -> None:
    high_water = connection.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM message_log"
    ).fetchone()[0]
    if high_water != rows_checked_through_on(connection):
        record_rows_checked_on(connection, LogPosition(high_water))


def _write_first_rows(
    first_rows: Callable[[RowStore], object],
    owner_id: ActorStateOwnerId,
    connection: sqlite3.Connection,
) -> None:
    first_rows(SQLiteRows(connection, LogPosition(0)))
    if row_owner_on(connection) != owner_id:
        raise ValueError(
            f"The first rows of a Context must hold its own; context_id={owner_id!r}"
        )


def row_owner_on(connection: sqlite3.Connection) -> ActorStateOwnerId | None:
    """The Context this store of rows belongs to: the key of its `context` row."""

    owners = connection.execute(
        "SELECT key FROM object WHERE kind = ? LIMIT 2", (CONTEXT_ROW_KIND,)
    ).fetchall()
    if len(owners) > 1:
        raise ValueError("A store belongs to more than one Context")
    return ActorStateOwnerId(str(owners[0][0])) if owners else None


def stored_scope_on(connection: sqlite3.Connection) -> MessageScope | None:
    """Whose store this is; None for a Context store without its root."""

    if "actor_state_root" not in _read_tables(connection):
        owned = row_owner_on(connection) is not None
        return MessageScope.CONTEXT if owned else MessageScope.INSTANCE
    row = connection.execute(
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    return None if row is None else MessageScope(row[0])


async def _initialize_actor_state(
    connection: aiosqlite.Connection,
    plan: ActorStateInitialPlan,
) -> None:
    descriptors: list[ActorStatePartitionDescriptor] = []
    for delta in plan.partition_deltas:
        await connection.execute(
            """
            INSERT INTO actor_state_partition (
                partition, record_count, last_changed_position
            ) VALUES (?, ?, 0)
            """,
            (
                delta.partition.value,
                delta.record_count,
            ),
        )
        descriptors.append(
            ActorStatePartitionDescriptor(
                partition=delta.partition,
                record_count=delta.record_count,
                last_changed_position=LogPosition(0),
            )
        )
        for record in delta.upserts:
            await connection.execute(
                """
                INSERT INTO actor_state_record (
                    partition, record_key, ordinal, payload_json, payload_sha256,
                    last_changed_position
                ) VALUES (?, ?, ?, ?, ?, 0)
                """,
                (
                    delta.partition.value,
                    str(record.record_key),
                    record.ordinal,
                    pack_record_payload(str(record.payload_json)),
                    str(record.payload_sha256),
                ),
            )
        if delta.partition is ActorStatePartition.CONTEXT_MESSAGE:
            await run_on_connection_thread(
                connection,
                partial(
                    write_message_index_on,
                    rows=tuple(
                        message_index_row(
                            record.ordinal,
                            str(record.record_key),
                            str(record.payload_json),
                        )
                        for record in delta.upserts
                    ),
                ),
            )
    descriptor_tuple = tuple(descriptors)
    await connection.execute(
        """
        INSERT INTO actor_state_root (
            singleton, scope, owner_id, position, root_sha256
        ) VALUES (1, ?, ?, 0, ?)
        """,
        (
            plan.scope.value,
            str(plan.owner_id),
            str(digest_partition_descriptors(descriptor_tuple)),
        ),
    )


def read_store_generation(path: Path) -> int:
    """Return the store generation from a read-only, structurally valid SQLite file."""

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(readonly_uri(path), uri=True)
        generation_row = connection.execute("PRAGMA user_version").fetchone()
        generation = _generation_from_row(generation_row, path=path)
        _validate_format_id(
            connection.execute("PRAGMA application_id").fetchone(),
            path=path,
            generation=generation,
        )
        return generation
    except sqlite3.DatabaseError as error:
        raise LegacyRuntimeStateDetected(
            path=path,
            detected_tables=(),
            actual_generation=-1,
            expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
            reason=f"invalid_sqlite_database error={error}",
        ) from error
    finally:
        if connection is not None:
            connection.close()


def generation_tables(generation: int) -> tuple[str, ...]:
    """Return the exact structural table contract declared for a store revision."""
    tables = _EXPECTED_TABLES_BY_GENERATION.get(generation)
    if tables is None:
        raise ValueError(f"Unknown message log generation: {generation}")
    return tables


def validate_store_at_generation(path: Path, generation: int) -> None:
    """Validate a store against the exact structure of one target generation."""

    generation_tables(generation)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(readonly_uri(path), uri=True)
        _validate_store_on_connection(connection, path=path, generation=generation)
    except sqlite3.DatabaseError as error:
        raise LegacyRuntimeStateDetected(
            path=path,
            detected_tables=(),
            actual_generation=-1,
            expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
            reason=f"invalid_sqlite_database error={error}",
        ) from error
    finally:
        if connection is not None:
            connection.close()


def _validate_store_on_connection(
    connection: sqlite3.Connection,
    *,
    path: Path,
    generation: int,
) -> None:
    expected_tables = generation_tables(generation)
    actual_generation = _generation_from_row(
        connection.execute("PRAGMA user_version").fetchone(),
        path=path,
    )
    _validate_format_id(
        connection.execute("PRAGMA application_id").fetchone(),
        path=path,
        generation=actual_generation,
    )
    tables = _read_tables(connection)
    if actual_generation != generation:
        _raise_legacy(
            path=path,
            tables=tables,
            actual_generation=actual_generation,
            reason=(
                "store_generation_mismatch "
                f"actual={actual_generation} expected={generation}"
            ),
        )
    if generation == CURRENT_MESSAGE_LOG_GENERATION and (
        "actor_state_root" not in tables
    ):
        expected_tables = ROW_TABLES
    auxiliary_tables = {
        # Derived rows a released Instance kept; the upgrade drops them.
        "run_projection": (
            """
            CREATE TABLE run_projection (
                context_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                provisioning_message_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                PRIMARY KEY (context_id, run_id)
            )
            """,
            MessageScope.INSTANCE,
        ),
        RECEIPT_WORK_TABLE: (RECEIPT_WORK_TABLE_SQL, MessageScope.CONTEXT),
        RECEIPT_BUCKET_TABLE: (RECEIPT_BUCKET_TABLE_SQL, MessageScope.CONTEXT),
        HISTORY_CHECK_TABLE: (HISTORY_CHECK_TABLE_SQL, None),
        # What recorded requests said; unlike the rows above, nothing rebuilds it.
        PROMPT_SECTION_TABLE: (PROMPT_SECTION_TABLE_SQL, MessageScope.CONTEXT),
        WORK_TERMINAL_TABLE: (WORK_TERMINAL_TABLE_SQL, MessageScope.CONTEXT),
        # Derived from the Message records; written with them.
        MESSAGE_INDEX_TABLE: (MESSAGE_INDEX_TABLE_SQL, MessageScope.CONTEXT),
        MESSAGE_CHANNEL_TABLE: (MESSAGE_CHANNEL_TABLE_SQL, MessageScope.CONTEXT),
        "receipt_step": (
            """
            CREATE TABLE receipt_step (
                step_id TEXT PRIMARY KEY,
                position INTEGER NOT NULL CHECK (position >= 0),
                payload_json TEXT NOT NULL
            )
            """,
            MessageScope.CONTEXT,
        ),
    }
    if (
        tuple(table for table in tables if table not in auxiliary_tables)
        != expected_tables
    ):
        _raise_legacy(
            path=path,
            tables=tables,
            actual_generation=actual_generation,
            reason=(
                "generation_tables_mismatch "
                f"actual={tables!r} expected={expected_tables!r}"
            ),
        )
    scope = stored_scope_on(connection)
    for table in tables:
        if table not in auxiliary_tables:
            continue
        expected_sql, expected_scope = auxiliary_tables[table]
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if (
            row is None
            or _normalize_sql(row[0]) != _normalize_sql(expected_sql)
            or (expected_scope is not None and scope is not expected_scope)
        ):
            _raise_legacy(
                path=path,
                tables=tables,
                actual_generation=actual_generation,
                reason="derived_projection_schema_mismatch",
            )
    if generation >= 6:
        if scope is MessageScope.CONTEXT:
            indexes = connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = ? AND sql IS NOT NULL",
                (WORK_TERMINAL_TABLE,),
            ).fetchall()
            if WORK_TERMINAL_TABLE not in tables or (
                tuple((name, _normalize_sql(sql)) for name, sql in indexes)
                != ((WORK_TERMINAL_INDEX, _normalize_sql(WORK_TERMINAL_INDEX_SQL)),)
            ):
                _raise_legacy(
                    path=path,
                    tables=tables,
                    actual_generation=actual_generation,
                    reason="work_terminal_projection_schema_mismatch",
                )
            message_indexes = connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = ? AND sql IS NOT NULL ORDER BY name",
                (MESSAGE_INDEX_TABLE,),
            ).fetchall()
            if MESSAGE_INDEX_TABLE not in tables or {
                str(name): _normalize_sql(sql) for name, sql in message_indexes
            } != {
                name: _normalize_sql(sql)
                for name, sql in MESSAGE_INDEX_INDEX_SQL.items()
            }:
                _raise_legacy(
                    path=path,
                    tables=tables,
                    actual_generation=actual_generation,
                    reason="message_index_schema_mismatch",
                )
    _validate_message_log_schema(
        connection,
        path=path,
        generation=actual_generation,
    )
    _validate_object_schema(connection, path=path, generation=actual_generation)
    _validate_message_log_rows(
        connection,
        path=path,
        generation=actual_generation,
    )
    if "actor_state_root" in tables:
        _validate_actor_current_state_schema(
            connection,
            path=path,
            generation=actual_generation,
        )


def validate_existing_store(path: Path) -> int:
    """Require and validate a store already at the exact current generation."""

    validate_store_at_generation(path, CURRENT_MESSAGE_LOG_GENERATION)
    return CURRENT_MESSAGE_LOG_GENERATION


def readonly_uri(path: Path) -> str:
    return f"{path.as_uri()}?mode=ro"


def _read_tables(connection: sqlite3.Connection) -> tuple[str, ...]:
    table_rows = connection.execute(
        """
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
        """
    ).fetchall()
    return tuple(str(row[0]) for row in table_rows)


def _validate_message_log_schema(
    connection: sqlite3.Connection,
    *,
    path: Path,
    generation: int,
) -> None:
    table_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'message_log'"
    ).fetchone()
    table_sql = table_row[0] if table_row is not None else None
    column_rows = connection.execute("PRAGMA table_info(message_log)").fetchall()
    columns = tuple(str(row[1]) for row in column_rows)
    index_rows = connection.execute(
        """
        SELECT name, sql FROM sqlite_master
        WHERE type = 'index' AND tbl_name = 'message_log' AND sql IS NOT NULL
        ORDER BY name
        """
    ).fetchall()
    indexes = {
        str(row[0]): str(row[1])
        for row in index_rows
        if row[0] is not None and row[1] is not None
    }
    expected_indexes = {
        name: _normalize_sql(statement) for name, statement in INDEX_SQL.items()
    }
    normalized_indexes = {
        name: _normalize_sql(statement) for name, statement in indexes.items()
    }
    if (
        not isinstance(table_sql, str)
        or _normalize_sql(table_sql) != _normalize_sql(TABLE_SQL)
        or columns != EXPECTED_COLUMNS
        or any(
            normalized_indexes.get(name) != sql
            for name, sql in expected_indexes.items()
        )
        or any(
            name not in expected_indexes
            and _normalize_sql(AUXILIARY_INDEX_SQL.get(name, "")) != sql
            for name, sql in normalized_indexes.items()
        )
    ):
        _raise_legacy(
            path=path,
            tables=("message_log",),
            actual_generation=generation,
            reason=(
                "message_log_schema_mismatch "
                f"columns={columns!r} indexes={tuple(normalized_indexes)!r}"
            ),
        )


def _validate_object_schema(
    connection: sqlite3.Connection, *, path: Path, generation: int
) -> None:
    if generation != CURRENT_MESSAGE_LOG_GENERATION:
        return
    stored = {
        str(name): _normalize_sql(str(sql))
        for name, sql in connection.execute(
            "SELECT name, sql FROM sqlite_schema "
            "WHERE tbl_name IN (?, ?) AND sql IS NOT NULL",
            OBJECT_TABLES,
        )
    }
    if stored != {name: _normalize_sql(sql) for name, sql in OBJECT_SCHEMA_SQL.items()}:
        _raise_legacy(
            path=path,
            tables=OBJECT_TABLES,
            actual_generation=generation,
            reason="object_schema_mismatch",
        )


def _validate_message_log_rows(
    connection: sqlite3.Connection,
    *,
    path: Path,
    generation: int,
) -> None:
    # Retained rows never change: only rows after the checked position are read.
    through = int(rows_checked_through_on(connection))
    sequence = connection.execute(
        "SELECT COUNT(*), COALESCE(MIN(seq), ?), COALESCE(MAX(seq), ?) "
        "FROM message_log WHERE seq > ?",
        (through, through, through),
    ).fetchone()
    checked_end = (
        through == 0
        or connection.execute(
            "SELECT 1 FROM message_log WHERE seq = ?", (through,)
        ).fetchone()
        is not None
    )
    invalid_command = connection.execute(
        """
        SELECT command_id FROM message_log
        WHERE seq > ?
        GROUP BY command_id
        HAVING COUNT(*) != MIN(batch_size)
            OR MIN(batch_size) != MAX(batch_size)
            OR MIN(batch_index) != 0
            OR MAX(batch_index) != COUNT(*) - 1
            OR COUNT(DISTINCT command_fingerprint) != 1
            OR MAX(seq) - MIN(seq) + 1 != COUNT(*)
            OR MIN(seq - batch_index) != MAX(seq - batch_index)
        LIMIT 1
        """,
        (through,),
    ).fetchone()
    reused_command = connection.execute(
        """
        SELECT later.command_id FROM message_log AS later
        WHERE later.seq > ? AND EXISTS (
            SELECT 1 FROM message_log AS earlier
            WHERE earlier.command_id = later.command_id AND earlier.seq <= ?
        )
        LIMIT 1
        """,
        (through, through),
    ).fetchone()
    invalid_fingerprint = connection.execute(
        """
        SELECT command_id FROM message_log
        WHERE seq > ? AND (
            length(command_fingerprint) != 64
            OR command_fingerprint GLOB '*[^0-9a-f]*'
        )
        LIMIT 1
        """,
        (through,),
    ).fetchone()
    invalid_relation = connection.execute(
        """
        SELECT child.message_id
        FROM message_log AS child
        LEFT JOIN message_log AS reply_parent
          ON reply_parent.message_id = child.reply_to
        LEFT JOIN message_log AS causal_parent
          ON causal_parent.message_id = child.caused_by
        WHERE child.seq > ? AND ((
            child.reply_to IS NOT NULL
            AND (reply_parent.seq IS NULL OR reply_parent.seq >= child.seq)
        ) OR (
            child.caused_by IS NOT NULL
            AND (causal_parent.seq IS NULL OR causal_parent.seq >= child.seq)
        ))
        LIMIT 1
        """,
        (through,),
    ).fetchone()
    valid_sequence = (
        sequence is not None
        and isinstance(sequence[0], int)
        and isinstance(sequence[1], int)
        and isinstance(sequence[2], int)
        and checked_end
        and (
            sequence[0] == 0
            or (sequence[1] == through + 1 and sequence[2] == through + sequence[0])
        )
    )
    if (
        not valid_sequence
        or invalid_command is not None
        or reused_command is not None
        or invalid_fingerprint is not None
        or invalid_relation is not None
    ):
        _raise_legacy(
            path=path,
            tables=("message_log",),
            actual_generation=generation,
            reason=(
                "message_log_row_invariant_failure "
                f"sequence={sequence!r} invalid_command={invalid_command!r} "
                f"reused_command={reused_command!r} "
                f"invalid_fingerprint={invalid_fingerprint!r} "
                f"invalid_relation={invalid_relation!r}"
            ),
        )


def _validate_actor_current_state_schema(
    connection: sqlite3.Connection,
    *,
    path: Path,
    generation: int,
) -> None:
    expected = {
        "actor_state_root": (
            ACTOR_STATE_ROOT_TABLE_SQL,
            (
                "singleton",
                "scope",
                "owner_id",
                "position",
                "root_sha256",
            ),
        ),
        "actor_state_partition": (
            ACTOR_STATE_PARTITION_TABLE_SQL,
            (
                "partition",
                "record_count",
                "last_changed_position",
            ),
        ),
        "actor_state_record": (
            ACTOR_STATE_RECORD_TABLE_SQL,
            (
                "partition",
                "record_key",
                "ordinal",
                "payload_json",
                "payload_sha256",
                "last_changed_position",
            ),
        ),
    }
    invalid_tables: list[str] = []
    for table, (expected_sql, expected_columns) in expected.items():
        table_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        table_sql = table_row[0] if table_row is not None else None
        column_rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
        columns = tuple(str(row[1]) for row in column_rows)
        if (
            not isinstance(table_sql, str)
            or _normalize_sql(table_sql) != _normalize_sql(expected_sql)
            or columns != expected_columns
        ):
            invalid_tables.append(table)
    if invalid_tables:
        _raise_legacy(
            path=path,
            tables=CURRENT_EXPECTED_TABLES,
            actual_generation=generation,
            reason=(
                "actor_current_state_schema_mismatch "
                f"invalid_tables={tuple(invalid_tables)!r}"
            ),
        )


def _generation_from_row(
    row: tuple[object, ...] | None,
    *,
    path: Path,
) -> int:
    if row is None or not isinstance(row[0], int):
        raise LegacyRuntimeStateDetected(
            path=path,
            detected_tables=(),
            actual_generation=-1,
            expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
            reason=f"invalid_user_version_row={row!r}",
        )
    return row[0]


def _validate_format_id(
    row: tuple[object, ...] | None,
    *,
    path: Path,
    generation: int,
) -> None:
    if row is None or not isinstance(row[0], int) or row[0] != PERSISTENCE_FORMAT_ID:
        _raise_legacy(
            path=path,
            tables=CURRENT_EXPECTED_TABLES,
            actual_generation=generation,
            reason=(
                "persistence_format_id_mismatch "
                f"actual={None if row is None else row[0]!r} "
                f"expected={PERSISTENCE_FORMAT_ID!r}"
            ),
        )


def _raise_legacy(
    *,
    path: Path,
    tables: tuple[str, ...],
    actual_generation: int,
    reason: str,
) -> None:
    raise LegacyRuntimeStateDetected(
        path=path,
        detected_tables=tables,
        actual_generation=actual_generation,
        expected_generation=CURRENT_MESSAGE_LOG_GENERATION,
        reason=reason,
    )


def _normalize_sql(statement: str) -> str:
    return " ".join(statement.rstrip("; ").split())


__all__ = [
    "ACTOR_STATE_PARTITION_TABLE_SQL",
    "ACTOR_STATE_RECORD_TABLE_SQL",
    "ACTOR_STATE_ROOT_TABLE_SQL",
    "AUXILIARY_INDEX_SQL",
    "CURRENT_EXPECTED_TABLES",
    "CURRENT_MESSAGE_LOG_GENERATION",
    "EXPECTED_COLUMNS",
    "INDEX_SQL",
    "NAMED_TIME_INDEX",
    "PERSISTENCE_FORMAT_ID",
    "PERSISTENCE_FORMAT_REVISION",
    "ROW_TABLES",
    "TABLE_SQL",
    "initialize_auxiliary_storage",
    "initialize_store",
    "read_store_generation",
    "readonly_uri",
    "row_owner_on",
    "stored_scope_on",
    "validate_existing_store",
    "validate_store_at_generation",
]
