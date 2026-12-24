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
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.instance.upgrade_snapshot import (
    read_upgrade_snapshot,
    upgrade_snapshot_store,
)
from perdura.infra.persistence.message_log.current_state_record import (
    CURRENT_STATE_RECORD_QUERY,
    stored_record,
)
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.schema import readonly_uri
from perdura.kernel.actor.instance_state_contracts import INSTANCE_CONTEXT_PROVISIONING
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    ActorStateStoredRecord,
    StoredPayloadDamaged,
    actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.messaging.message_log import LegacyRuntimeStateDetected
from perdura.primitive.identities import ContextId
from pydantic import ValidationError

_PRIMARY_RESULT_CODE = 0xFF
# Where revision 5 kept the Context directory, keyed by the bare Context id.
_RETIRED_DIRECTORY_PARTITION = "instance.context_directory_entry"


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


def _was_ready(instance_root: Path, context_id: ContextId) -> bool:
    """Whether the Instance before the switch had this Context, with a store.

    The version before the switch may have kept the directory in its own
    revision 5 partition, under the bare Context id, or in the directory
    partition of the current revision.
    """

    store = upgrade_snapshot_store(
        instance_root,
        instance_message_log_path(instance_root).relative_to(instance_root),
    )
    try:
        payload = _payload(
            store,
            INSTANCE_CONTEXT_PROVISIONING.partition.value,
            actor_state_record_key(INSTANCE_CONTEXT_PROVISIONING.kind, str(context_id)),
        )
        if payload is None:
            payload = _payload(
                store,
                _RETIRED_DIRECTORY_PARTITION,
                actor_state_record_key(str(context_id)),
            )
        entry = (
            None
            if payload is None
            else INSTANCE_CONTEXT_PROVISIONING.payload_adapter.validate_json(payload)
        )
    except (ValueError, sqlite3.DatabaseError):
        return False
    return (
        isinstance(entry, ContextDirectoryEntry)
        and entry.phase is ContextProvisioningPhase.READY
    )


def _payload(store: Path, partition: str, key: ActorStateRecordKey) -> str | None:
    """The intact payload text of one record, by its stored partition name."""

    with closing(sqlite3.connect(readonly_uri(store), uri=True)) as connection:
        row = connection.execute(
            "SELECT payload_json, payload_sha256 FROM actor_state_record "
            "WHERE partition = ? AND record_key = ?",
            (partition, str(key)),
        ).fetchone()
    if row is None:
        return None
    text = unpack_record_payload(row[0])
    if sha256(text.encode("utf-8")).hexdigest() != row[1]:
        raise ValueError(f"A stored payload is damaged; partition={partition!r}")
    return text


def _record(
    store: Path, partition: ActorStatePartition, key: ActorStateRecordKey
) -> ActorStateStoredRecord | None:
    with closing(sqlite3.connect(readonly_uri(store), uri=True)) as connection:
        row = connection.execute(
            CURRENT_STATE_RECORD_QUERY, (partition.value, str(key))
        ).fetchone()
    return None if row is None else stored_record(tuple(row))


def _damages(
    error: BaseException,
) -> Iterator[StoredPayloadDamaged | sqlite3.DatabaseError]:
    """The damage to stored bytes that a refusal states as its cause."""

    if isinstance(error, StoredPayloadDamaged):
        yield error
    elif isinstance(error, sqlite3.DatabaseError):
        if _is_corruption(error):
            yield error
    elif isinstance(error, ValidationError):
        for item in error.errors():
            stated = item.get("ctx", {}).get("error")
            if isinstance(stated, StoredPayloadDamaged):
                yield stated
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


def _holds(store: Path, damage: StoredPayloadDamaged | sqlite3.DatabaseError) -> bool:
    """Whether the store of the snapshot has this damage too."""

    try:
        if isinstance(damage, StoredPayloadDamaged):
            _record(store, damage.partition, damage.record_key)
            return False
        with closing(sqlite3.connect(readonly_uri(store), uri=True)) as connection:
            checked = connection.execute("PRAGMA quick_check(1)").fetchone()
        return checked != ("ok",)
    except (ValueError, sqlite3.DatabaseError) as error:
        return any(True for _ in _damages(error))


__all__ = ["unreadable_before_switch"]
