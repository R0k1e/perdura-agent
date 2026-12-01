"""Publish and hydrate the owning Context's private syscall result bodies."""

from pathlib import Path

from perdura.abi.json import is_string_object_dict
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.operation.result_storage import HistoryBlob, ResultValueRef
from perdura.kernel.syscall.messages import SyscallSucceeded
from perdura.primitive.json import canonical_json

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
