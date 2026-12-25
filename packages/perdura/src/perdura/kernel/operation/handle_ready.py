"""Canonical durable Message contract for asynchronous Handle readiness."""

from __future__ import annotations

from perdura.abi.json import JsonValue
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.tool.handle_ready import HandleReady
from perdura.primitive.identities import SchemaVersion

HANDLE_READY = parse_message_name("handle.ready")

HANDLE_READY_SCHEMA_VERSION = SchemaVersion(1)
"""The version every `handle.ready` this build writes carries."""
HANDLE_READY_DECODABLE_VERSIONS = frozenset({HANDLE_READY_SCHEMA_VERSION})
"""The versions a stored `handle.ready` may carry and still be read."""


def decode_handle_ready(
    payload: JsonValue, *, schema_version: SchemaVersion
) -> HandleReady:
    """One stored `handle.ready` payload at the accepted schema version."""

    if schema_version not in HANDLE_READY_DECODABLE_VERSIONS:
        raise ValueError(
            "handle.ready schema version is not the accepted revision; "
            f"schema_version={int(schema_version)}"
        )
    return HandleReady.model_validate(payload)


__all__ = [
    "HANDLE_READY",
]
