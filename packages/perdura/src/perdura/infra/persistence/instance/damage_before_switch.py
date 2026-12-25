"""Whether a Context that does not open was unreadable before a version switch.

The upgrade snapshot holds the Instance as the version before the switch left
it, so it answers this without a record of its own:

- It leaves out a Context store that version could not read, or did not find.
- It holds a copy of every other store. Damage to stored bytes shows in that
  copy as it does in the store, whichever version reads it.
- A store the installed version could not upgrade keeps its older format. It
  was damaged before when its copy holds damage anywhere: the upgrade may read
  every record.

Any other refusal, such as a record the installed version does not understand,
counts as caused by the switch.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
    upgrade_snapshot_store,
)
from perdura.infra.persistence.instance.upgrade_snapshot import read_upgrade_snapshot
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.rows import CONTEXT
from perdura.kernel.messaging.message_log import (
    LegacyRuntimeStateDetected,
    StoredRowInvalid,
)
from perdura.kernel.messaging.rows import RowReader, row_key
from perdura.primitive.identities import ContextId, LogPosition

_PRIMARY_RESULT_CODE = 0xFF
# Where a released version kept the Context directory.
_RELEASED_DIRECTORY_PARTITION = "instance.context_directory_entry"


def unreadable_before_switch(
    instance_root: Path, context_id: ContextId, refusal: BaseException
) -> bool:
    """Whether the retained snapshot shows the damage that refused this Context.

    Without a snapshot no switch is in progress and nothing shows it.
    """

    manifest = read_upgrade_snapshot(instance_root)
    if manifest is None:
        return False
    store = context_store_path(instance_root, context_id).relative_to(instance_root)
    if store not in manifest.stores:
        return _was_ready(instance_root, context_id)
    copy = upgrade_snapshot_store(instance_root, store)
    if any(_not_upgraded(item) for item in _chain(refusal)):
        return _damaged_anywhere(copy)
    return any(_holds(copy, damage) for damage in _damages(refusal))


def _chain(error: BaseException) -> Iterator[BaseException]:
    yield error
    if error.__cause__ is not None:
        yield from _chain(error.__cause__)


def _not_upgraded(error: BaseException) -> bool:
    """A store this start could not upgrade still has its older format."""

    return (
        isinstance(error, LegacyRuntimeStateDetected)
        and 0 < error.actual_generation < error.expected_generation
    )


def _damaged_anywhere(store: Path) -> bool:
    """Whether a page of the store or one of its records is not as written."""

    try:
        with closing(sqlite3.connect(readonly_uri(store), uri=True)) as connection:
            if connection.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                return True
            for payload, digest in connection.execute(
                "SELECT payload_json, payload_sha256 FROM actor_state_record"
            ):
                text = unpack_record_payload(payload)
                if sha256(text.encode("utf-8")).hexdigest() != digest:
                    return True
    except ValueError:
        # A packed payload that does not unpack.
        return True
    except sqlite3.DatabaseError as error:
        return _is_corruption(error)
    return False


def _is_released(connection: sqlite3.Connection) -> bool:
    """Whether a released version wrote this store, which kept no rows."""

    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE name = 'actor_state_record'"
        ).fetchone()
        is not None
    )


def _was_ready(instance_root: Path, context_id: ContextId) -> bool:
    """Whether the Instance before the switch had this Context, with a store.

    A released version kept the directory in a partition; the current one keeps
    it as rows.
    """

    store = upgrade_snapshot_store(
        instance_root,
        instance_message_log_path(instance_root).relative_to(instance_root),
    )
    key = row_key(str(context_id))
    try:
        with closing(sqlite3.connect(readonly_uri(store), uri=True)) as connection:
            if not _is_released(connection):
                rows = RowReader(SQLiteRows(connection, LogPosition(0)))
                entry = rows.get(CONTEXT, str(context_id))
            else:
                payload = connection.execute(
                    "SELECT payload_json FROM actor_state_record "
                    "WHERE partition = ? AND record_key = ?",
                    (_RELEASED_DIRECTORY_PARTITION, key),
                ).fetchone()
                entry = (
                    None
                    if payload is None
                    else CONTEXT.decode(key, unpack_record_payload(payload[0]))
                )
    except (ValueError, StoredRowInvalid, sqlite3.DatabaseError):
        return False
    return (
        isinstance(entry, ContextDirectoryEntry)
        and entry.phase is ContextProvisioningPhase.READY
    )


def _damages(
    error: BaseException,
) -> Iterator[StoredRowInvalid | sqlite3.DatabaseError]:
    """The damage to stored bytes that a refusal states as its cause."""

    if isinstance(error, StoredRowInvalid):
        yield error
    elif isinstance(error, sqlite3.DatabaseError):
        if _is_corruption(error):
            yield error
    elif isinstance(error, BaseExceptionGroup):
        for member in error.exceptions:
            yield from _damages(member)
    if error.__cause__ is not None:
        yield from _damages(error.__cause__)


def _is_corruption(error: sqlite3.DatabaseError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(code, int) and code & _PRIMARY_RESULT_CODE in {
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    }


def _holds(store: Path, damage: StoredRowInvalid | sqlite3.DatabaseError) -> bool:
    """Whether the store of the snapshot has this damage too.

    The upgrade of a released store checks each record it reads, so a damaged
    row of an upgraded store was damaged afterwards.
    """

    try:
        with closing(sqlite3.connect(readonly_uri(store), uri=True)) as connection:
            if not isinstance(damage, StoredRowInvalid):
                checked = connection.execute("PRAGMA quick_check(1)").fetchone()
                return checked != ("ok",)
            if _is_released(connection):
                return False
            SQLiteRows(connection, LogPosition(0)).get(damage.kind, damage.key)
            return False
    except (ValueError, StoredRowInvalid, sqlite3.DatabaseError) as error:
        return any(True for _ in _damages(error))


__all__ = ["unreadable_before_switch"]
