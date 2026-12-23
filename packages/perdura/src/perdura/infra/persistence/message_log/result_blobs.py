"""Publish and hydrate a Context's result bodies, and read its value index."""

import sqlite3
from contextlib import closing
from pathlib import Path

from perdura.abi.execution.python_value import PythonValueId
from perdura.abi.json import is_string_object_dict
from perdura.abi.plugin.resource import ResourceDigest
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.context.partitions.value import CONTEXT_VALUE
from perdura.kernel.context.value_index import VALUE_KEY
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordKey,
    actor_state_record_key,
    parse_actor_state_record_key,
)
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.operation.result_storage import HistoryBlob, ResultValueRef
from perdura.kernel.syscall.messages import SyscallSucceeded
from perdura.primitive.json import canonical_json

from .schema import readonly_uri

# Partitions whose Operation records keep a referenced result body out of line.
RESULT_BODY_PARTITIONS = frozenset(
    (
        ActorStatePartition.CONTEXT_OPERATION,
        ActorStatePartition.CONTEXT_CURRENT_OPERATION,
    )
)


def publish_result_body(
    store: ContentAddressedResourceStore, fact: SyscallSucceeded
) -> None:
    if fact.value_ref is not None:
        store.put(fact.value_ref.checked_body(fact.result.value))


def compacted_result_payload(payload: dict[str, object]) -> str:
    result = payload.get("result")
    if not is_string_object_dict(result) or "value" not in result:
        raise ValueError("Referenced syscall payload has no result value")
    return canonical_json({**payload, "result": {**result, "value": None}})


def hydrate_result_payload(
    payload: object,
    *,
    database: Path,
    owner_database: Path | None = None,
    bodies: dict[HistoryBlob, bytes] | None = None,
) -> object:
    if not is_string_object_dict(payload) or payload.get("value_ref") is None:
        return payload
    result = payload.get("result")
    if (
        not is_string_object_dict(result)
        or "value" not in result
        or result["value"] is not None
    ):
        raise ValueError("Referenced syscall payload requires an empty inline value")
    reference = ResultValueRef.model_validate(payload["value_ref"])
    body = bodies.get(reference.blob) if bodies is not None else None
    if body is None:
        store = ContentAddressedResourceStore(
            store_resources_root((owner_database or database).parent)
        )
        body = store.read_history_body(reference.blob.sha256, reference.blob.size)
        if bodies is not None:
            bodies[reference.blob] = body
    return {**payload, "result": {**result, "value": reference.decode(body)}}


def read_indexed_value_digest(
    database: Path, python_value_id: PythonValueId
) -> ResourceDigest | None:
    """The digest the value index records for one value identity, if any.

    Only a reference recorded before values carried their digest needs this.
    None when the store or the entry does not exist.
    """

    if not database.is_file():
        return None
    prefix = f"{actor_state_record_key(VALUE_KEY, str(python_value_id))}\0"
    with closing(sqlite3.connect(readonly_uri(database), uri=True)) as connection:
        try:
            row = connection.execute(
                "SELECT record_key FROM actor_state_record "
                "WHERE partition = ? AND record_key > ? AND record_key < ? "
                "ORDER BY ordinal LIMIT 1",
                (CONTEXT_VALUE.partition.value, prefix, f"{prefix[:-1]}\x01"),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
    if row is None:
        return None
    return ResourceDigest(parse_actor_state_record_key(ActorStateRecordKey(row[0]))[-1])
