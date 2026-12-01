"""How the native calls a provider sent cross the Plugin ABI.

Every adapter that reads native calls reads them off its own wire as
`NativeCallPart`s, in model order, and `native_calls` is the one projection of
those parts onto a `ModelCompletion`: the first call is its tool call, every
later call an additional call kept as received. No adapter counts
calls. The first call is parsed; an unreadable envelope remains malformed
evidence for the Step to classify.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from enum import StrEnum, unique
from typing import NamedTuple

from perdura.abi.json import JsonValue, validate_json_object_projection
from perdura.abi.plugin.provider import (
    ModelAdditionalCall,
    ModelOutputItemCounts,
    ModelToolCall,
)

__all__ = [
    "NO_NATIVE_CALLS",
    "NativeCallPart",
    "NativeCallShape",
    "NativeCallShapeError",
    "NativeCalls",
    "native_calls",
    "output_limit_calls",
]


class NativeCallPart(NamedTuple):
    """One native call as an adapter read it off the wire.

    Type-boundary rationale: `arguments` is what the provider sent -- JSON
    text, an already decoded mapping, or nothing -- so it stays `object` until
    this module reads it.
    """

    call_id: object
    name: object
    arguments: object


@unique
class NativeCallShape(StrEnum):
    """Why a generation's first native call cannot be a `ModelToolCall`."""

    ARGUMENTS_NOT_JSON = "native_call_arguments_not_json"
    ARGUMENTS_NOT_OBJECT = "native_call_arguments_not_object"
    MISSING_ID = "native_call_missing_id"
    MISSING_NAME = "native_call_missing_name"


class NativeCallShapeError(ValueError):
    """The first native call has a shape no Step can run."""

    def __init__(self, shape: NativeCallShape, *, location: str) -> None:
        super().__init__(
            f"{location}: the first native call is malformed; "
            f"response_shape={shape.value}"
        )
        self.shape = shape

    @property
    def context(self) -> dict[str, JsonValue]:
        """What a ProviderError built from this refusal states."""

        return {"response_shape": self.shape.value}


class NativeCalls(NamedTuple):
    """A generation's first call, and every later call as received."""

    tool_calls: tuple[ModelToolCall, ...]
    additional_calls: tuple[ModelAdditionalCall, ...]
    malformed_call: ModelAdditionalCall | None = None
    item_counts: ModelOutputItemCounts | None = None


NO_NATIVE_CALLS = NativeCalls(tool_calls=(), additional_calls=())


def native_calls(parts: Sequence[NativeCallPart], *, location: str) -> NativeCalls:
    """Project received calls, in model order, onto the ABI shape."""

    if not parts:
        return NO_NATIVE_CALLS
    first, *later = parts
    try:
        call = _first_call(first, location=location)
    except NativeCallShapeError:
        return NativeCalls(
            (), tuple(_additional_call(part) for part in later), _additional_call(first)
        )
    return NativeCalls(
        tool_calls=(call,),
        additional_calls=tuple(_additional_call(part) for part in later),
    )


def output_limit_calls(
    parts: Sequence[NativeCallPart], assistant_text: str, *, location: str
) -> tuple[str, NativeCalls]:
    """The content and calls of a reply that stopped at the output limit.

    A first call that is whole is kept as the call. A first call the limit
    cut off cannot be a call, so its raw argument text becomes the content,
    for the runtime to show and never to run. A reply with no call keeps its
    assistant text.
    """

    if not parts:
        return assistant_text, NO_NATIVE_CALLS
    calls = native_calls(parts, location=location)
    if calls.malformed_call is not None:
        return _argument_text(parts[0].arguments), NO_NATIVE_CALLS
    return assistant_text, calls


def _first_call(part: NativeCallPart, *, location: str) -> ModelToolCall:
    call_id = _text(part.call_id)
    if call_id is None:
        raise NativeCallShapeError(NativeCallShape.MISSING_ID, location=location)
    name = _text(part.name)
    if name is None:
        raise NativeCallShapeError(NativeCallShape.MISSING_NAME, location=location)
    raw_arguments = part.arguments
    if isinstance(raw_arguments, str):
        try:
            raw_arguments = json.loads(raw_arguments)
        except json.JSONDecodeError as exc:
            raise NativeCallShapeError(
                NativeCallShape.ARGUMENTS_NOT_JSON, location=location
            ) from exc
    if not isinstance(raw_arguments, Mapping):
        raise NativeCallShapeError(
            NativeCallShape.ARGUMENTS_NOT_OBJECT, location=location
        )
    return ModelToolCall(
        call_id=call_id,
        name=name,
        arguments=validate_json_object_projection(
            raw_arguments, location=f"{location}.arguments"
        ),
    )


def _additional_call(part: NativeCallPart) -> ModelAdditionalCall:
    return ModelAdditionalCall(
        call_id=_text(part.call_id),
        name=_text(part.name),
        arguments=_argument_text(part.arguments),
    )


def _text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value


def _argument_text(raw: object) -> str:
    if isinstance(raw, str):
        return raw
    if raw is None:
        return ""
    try:
        return json.dumps(raw, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(raw)
