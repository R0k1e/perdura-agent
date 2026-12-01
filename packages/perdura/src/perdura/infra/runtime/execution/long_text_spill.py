"""Spill long JSON string leaves into the Job value store and resolve them back."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.execution.long_text import (
    LONG_TEXT_KEY,
    LongTextMarker,
    LongTextMarkerBody,
    parse_long_text_marker,
)
from perdura.abi.json import JsonValue, project_boundary_model
from perdura.kernel.execution.python_value import (
    PythonValueCorrupt,
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueRepository,
    PythonValueSlot,
    PythonValueUnavailable,
)
from perdura.primitive.identities import OccurredAt
from perdura.primitive.text import (
    MAILBOX_ITEM_TEXT_CHAR_LIMIT,
    OBSERVATION_TEXT_CHAR_LIMIT,
    Keep,
    fold_text,
    whole_at,
)

UNAVAILABLE_LONG_TEXT_KEY = "unavailable_long_text"


def spill_json_value(
    value: JsonValue,
    *,
    repository: PythonValueRepository,
    created_at: OccurredAt,
) -> JsonValue:
    """Replace each string longer than the observation bound with a typed marker.

    A valid marker already in place is left unchanged. Any other JSON object
    that holds the reserved ``long_text`` key is refused.
    """

    marker = parse_long_text_marker(value)
    if marker is not None:
        return value
    if isinstance(value, dict):
        if LONG_TEXT_KEY in value:
            raise ValueError(
                "spill_json_value: JSON object already holds reserved key "
                f"{LONG_TEXT_KEY!r}"
            )
        return {
            key: spill_json_value(item, repository=repository, created_at=created_at)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            spill_json_value(item, repository=repository, created_at=created_at)
            for item in value
        ]
    if isinstance(value, str) and len(value) > OBSERVATION_TEXT_CHAR_LIMIT:
        return _spill_string(value, repository=repository, created_at=created_at)
    return value


def resolve_json_value(
    value: JsonValue,
    *,
    repository: PythonValueRepository,
) -> JsonValue:
    """Replace each marker with its whole body, or a stated unavailable fact."""

    marker = parse_long_text_marker(value)
    if marker is not None:
        try:
            return repository.read_text(marker.long_text.ref)
        except (PythonValueUnavailable, PythonValueCorrupt) as error:
            return {
                UNAVAILABLE_LONG_TEXT_KEY: {
                    "display": marker.long_text.display,
                    "total_characters": marker.long_text.total_characters,
                    "reason": f"{type(error).__name__}: {error}",
                }
            }
    if isinstance(value, dict):
        return {
            key: resolve_json_value(item, repository=repository)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [resolve_json_value(item, repository=repository) for item in value]
    return value


def _spill_string(
    text: str,
    *,
    repository: PythonValueRepository,
    created_at: OccurredAt,
) -> JsonValue:
    digest = sha256(text.encode("utf-8")).hexdigest()
    reference = repository.write_text(
        text,
        producer=PythonValueProducer(
            kind=PythonValueProducerKind.TEXT_CONTENT,
            producer_id=PythonValueProducerId(digest),
        ),
        slot=PythonValueSlot.LONG_TEXT,
        created_at=created_at,
    )
    # The mailbox coordinate does not exist yet. The stored fold names the
    # value id; render_gist retargets that line to the row's gist.
    display = fold_text(
        text,
        limit=MAILBOX_ITEM_TEXT_CHAR_LIMIT,
        keep=Keep.BOTH,
        where=whole_at(str(reference.python_value_id)),
    )
    return project_boundary_model(
        LongTextMarker(
            long_text=LongTextMarkerBody(
                ref=reference,
                total_characters=display.total_characters,
                display=display.text,
            )
        )
    )


__all__ = [
    "UNAVAILABLE_LONG_TEXT_KEY",
    "resolve_json_value",
    "spill_json_value",
]
