"""The closed references used to store large syscall values."""

from __future__ import annotations

import base64
from enum import StrEnum, unique
from hashlib import sha256

from perdura.abi.json import JsonValue
from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.resource.models import ByteCount
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

_MINIMUM_BODY_SIZE = 2048
_MAXIMUM_BODY_SIZE = 256 * 1024 * 1024
_JSON_VALUE = TypeAdapter(JsonValue)


class HistoryBlob(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sha256: ResourceDigest = Field(pattern=r"^[0-9a-f]{64}$")
    size: ByteCount = Field(ge=_MINIMUM_BODY_SIZE, le=_MAXIMUM_BODY_SIZE)


@unique
class ResultValueCodec(StrEnum):
    ENTROPY_BASE64 = "entropy_base64"
    JSON = "json"
    WRAPPED_RESULT_JSON = "wrapped_result_json"


class ResultValueRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    blob: HistoryBlob
    codec: ResultValueCodec
    inner_committed_message_ids: tuple[str, ...] = Field(
        default=(), exclude_if=lambda ids: not ids
    )

    def checked_body(self, value: JsonValue) -> bytes:
        encoded = _body(self.codec, value)
        if encoded is None:
            raise ValueError("Syscall result does not match its historical codec")
        body, inner_ids = encoded
        if (
            len(body) != self.blob.size
            or sha256(body).hexdigest() != self.blob.sha256
            or inner_ids != self.inner_committed_message_ids
        ):
            raise ValueError("Syscall result does not match its historical digest")
        return body

    def decode(self, body: bytes) -> JsonValue:
        if self.codec is ResultValueCodec.ENTROPY_BASE64:
            return {"data_b64": base64.b64encode(body).decode("ascii")}
        value = _JSON_VALUE.validate_json(body)
        if self.codec is ResultValueCodec.WRAPPED_RESULT_JSON:
            return {
                "kind": "succeeded",
                "result": {
                    "value": value,
                    "committed_message_ids": list(self.inner_committed_message_ids),
                },
            }
        return value


_CODEC_BY_SYSCALL = {
    "entropy.bytes": ResultValueCodec.ENTROPY_BASE64,
    "web.request": ResultValueCodec.JSON,
    "operation.result.read": ResultValueCodec.WRAPPED_RESULT_JSON,
}


def result_value_ref(name: str, value: JsonValue) -> ResultValueRef | None:
    codec = _CODEC_BY_SYSCALL.get(name)
    if codec is None:
        return None
    encoded = _body(codec, value)
    if encoded is None:
        return None
    body, inner_ids = encoded
    if not _MINIMUM_BODY_SIZE <= len(body) <= _MAXIMUM_BODY_SIZE:
        return None
    return ResultValueRef(
        blob=HistoryBlob(
            sha256=ResourceDigest(sha256(body).hexdigest()), size=ByteCount(len(body))
        ),
        codec=codec,
        inner_committed_message_ids=inner_ids,
    )


def _body(
    codec: ResultValueCodec, value: JsonValue
) -> tuple[bytes, tuple[str, ...]] | None:
    if codec is ResultValueCodec.JSON:
        return canonical_json(value).encode("utf-8"), ()
    if not isinstance(value, dict):
        return None
    if codec is ResultValueCodec.ENTROPY_BASE64:
        if set(value) != {"data_b64"} or not isinstance(data := value["data_b64"], str):
            return None
        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            return None
        if base64.b64encode(raw).decode("ascii") != data:
            return None
        return raw, ()
    if set(value) != {"kind", "result"} or value["kind"] != "succeeded":
        return None
    result = value["result"]
    if not isinstance(result, dict) or set(result) != {
        "value",
        "committed_message_ids",
    }:
        return None
    ids = result["committed_message_ids"]
    if not isinstance(ids, list):
        return None
    inner_ids: list[str] = []
    for item in ids:
        if not isinstance(item, str):
            return None
        inner_ids.append(item)
    return canonical_json(result["value"]).encode("utf-8"), tuple(inner_ids)
