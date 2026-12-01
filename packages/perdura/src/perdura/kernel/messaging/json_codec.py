"""Canonical UTF-8 JSON encoding shared by durable kernel contracts."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.primitive.json import canonical_json
from pydantic import BaseModel, JsonValue, TypeAdapter

_JSON_VALUE_ADAPTER = TypeAdapter(JsonValue)
_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


def canonical_model_json(payload: BaseModel) -> str:
    return canonical_json(payload.model_dump(mode="json"))


def parse_json_value(payload_json: str) -> JsonValue:
    return _JSON_VALUE_ADAPTER.validate_json(payload_json)


def parse_json_object(payload_json: str) -> JsonObject:
    return _JSON_OBJECT_ADAPTER.validate_json(payload_json)


__all__ = [
    "canonical_model_json",
    "parse_json_object",
    "parse_json_value",
]
