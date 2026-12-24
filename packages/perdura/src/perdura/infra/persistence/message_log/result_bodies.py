"""Keep a large call result once, as a file its fact and its row refer to."""

from __future__ import annotations

import json
from pathlib import Path

from perdura.abi.json import is_string_object_dict
from perdura.infra.persistence.instance.store_layout import store_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.operation.result_storage import HistoryBlob, ResultValueRef
from perdura.kernel.syscall.messages import SyscallSucceeded
from perdura.primitive.json import canonical_json
from pydantic import JsonValue, TypeAdapter

_REFERENCE = '"value_ref":'
_VALUE: TypeAdapter[JsonValue] = TypeAdapter(JsonValue)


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


def stored_body(body: str, *, database: Path) -> str:
    """A row body as stored: a result kept as a file leaves only its reference."""

    if _REFERENCE not in body:
        return body
    payload: object = json.loads(body)
    if not is_string_object_dict(payload) or payload.get("value_ref") is None:
        return body
    result = payload.get("result")
    if is_string_object_dict(result) and result.get("value") is not None:
        reference = ResultValueRef.model_validate(payload["value_ref"])
        ContentAddressedResourceStore(store_resources_root(database.parent)).put(
            reference.checked_body(_VALUE.validate_python(result["value"]))
        )
    return compacted_result_payload(payload)


def whole_body(body: str, *, database: Path) -> str:
    """The body with the result its reference names read back."""

    if _REFERENCE not in body:
        return body
    payload: object = json.loads(body)
    whole = hydrate_result_payload(payload, database=database)
    if whole is payload:
        return body
    return json.dumps(whole, ensure_ascii=False, separators=(",", ":"))
