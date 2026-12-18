"""Keep a Step's prompt record as a reference to the request that carried it.

The request Message of a Step's decision already holds its prompt in the
immutable MessageLog, byte for byte what the `context.step_prompt` record
holds. Storing both doubled the largest partition, so the record keeps only
the log position and the digest of the body it stands for. Reading resolves
the reference back to the exact stored body and refuses a body whose digest
differs, so a rendered prompt is the one that was recorded.
"""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256

from perdura.primitive.json import canonical_json

from .payload_bytes import decode_payload_bytes

_REFERENCE_KEY = "prompt_log_ref"
_PREFIX = f'{{"{_REFERENCE_KEY}":'
_REQUEST_NAME = "syscall.requested"


class PromptReferenceUnresolved(ValueError):
    """A prompt reference names no request body with its recorded digest."""


def is_prompt_reference(payload_json: str) -> bool:
    return payload_json.startswith(_PREFIX)


def prompt_reference_payload(seq: int, digest: str) -> str:
    return canonical_json({_REFERENCE_KEY: {"seq": seq, "sha256": digest}})


def _request_prompt_text(connection: sqlite3.Connection, seq: int) -> str | None:
    row = connection.execute(
        "SELECT data_json FROM message_log WHERE seq = ? AND name = ?",
        (seq, _REQUEST_NAME),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(decode_payload_bytes(row[0]))
    prompt = payload.get("prompt") if isinstance(payload, dict) else None
    return None if prompt is None else canonical_json(prompt)


def resolve_prompt_reference(connection: sqlite3.Connection, payload_json: str) -> str:
    """The recorded prompt body a reference stands for, digest-checked."""

    reference = json.loads(payload_json)[_REFERENCE_KEY]
    seq, digest = reference["seq"], reference["sha256"]
    body = _request_prompt_text(connection, seq)
    if body is None or sha256(body.encode("utf-8")).hexdigest() != digest:
        raise PromptReferenceUnresolved(
            "prompt reference does not resolve to its recorded body; "
            f"seq={seq!r} sha256={digest!r}"
        )
    return body


def referencing_payload(
    connection: sqlite3.Connection, *, seq: int, body: str, digest: str
) -> str | None:
    """The reference replacing `body`, or None when the log row cannot stand in."""

    if _request_prompt_text(connection, seq) != body:
        return None
    return prompt_reference_payload(seq, digest)


__all__ = [
    "PromptReferenceUnresolved",
    "is_prompt_reference",
    "prompt_reference_payload",
    "referencing_payload",
    "resolve_prompt_reference",
]
