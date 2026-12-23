"""Packed payloads of current-state records.

A record's canonical JSON is stored as text, or as one tagged zlib frame when
the frame is clearly smaller. The record's digest is always the digest of the
canonical text, so packing changes how the bytes rest and never what they are:
a reader unpacks the frame and the digest check applies to the exact text the
writer produced.
"""

from __future__ import annotations

import zlib

from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition

from .payload_bytes import decode_payload_bytes

_ZLIB = b"\x01"
# A payload below this size gains too little to be worth the CPU on each read.
PACK_THRESHOLD_BYTES = 512
_PACK_LEVEL = 1
_PACK_RATIO = 0.8


# Records the store indexes by a JSON field rest as text, which SQLite reads.
TEXT_PARTITIONS = frozenset((ActorStatePartition.CONTEXT_COMMUNICATION_MESSAGE,))


def pack_record_payload(
    payload: str, *, partition: ActorStatePartition | None = None
) -> str | bytes:
    """The value to store for one canonical payload of `partition`."""

    if partition in TEXT_PARTITIONS:
        return payload
    raw = payload.encode("utf-8")
    if len(raw) < PACK_THRESHOLD_BYTES:
        return payload
    compressed = zlib.compress(raw, _PACK_LEVEL)
    if len(compressed) < len(raw) * _PACK_RATIO:
        return _ZLIB + compressed
    return payload


def unpack_record_payload(value: object) -> str:
    """The canonical payload text of one stored value."""

    if isinstance(value, bytes):
        return decode_payload_bytes(value)
    if isinstance(value, str):
        return value
    raise ValueError("A record payload is stored as text or a packed frame")


__all__ = [
    "PACK_THRESHOLD_BYTES",
    "TEXT_PARTITIONS",
    "pack_record_payload",
    "unpack_record_payload",
]
