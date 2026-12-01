"""Plugin command keys application authority."""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256

from perdura.abi.json import JsonObject
from perdura.primitive.idempotency import IdempotencyKey
from pydantic import TypeAdapter


def _json_object(values: Mapping[str, object]) -> JsonObject:
    return TypeAdapter(JsonObject).validate_python(dict(values))


def _derived_key(key: IdempotencyKey, suffix: str) -> IdempotencyKey:
    return IdempotencyKey(sha256(f"{key}\x00{suffix}".encode()).hexdigest())
