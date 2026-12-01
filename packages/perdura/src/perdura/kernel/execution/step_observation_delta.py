"""Bounded, lossless edits for individual Step observation lanes."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from perdura.abi.notice.message import ExternalProtocolData
from perdura.kernel.messaging.json_codec import canonical_model_json
from perdura.primitive.identities import MessageId
from pydantic import BaseModel, ConfigDict, Field, JsonValue

MAX_OBSERVATION_HOPS = 31
_MAX_EDITS = 128
_MAX_PATH = 16

ObservationJson = Annotated[
    JsonValue, ExternalProtocolData(protocol="step.observation_json")
]
JsonPath = Annotated[tuple[str | int, ...], Field(max_length=_MAX_PATH)]


class EditKind(StrEnum):
    SET = "set"
    REMOVE = "remove"
    SPLICE = "splice"


class SetValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EditKind.SET] = EditKind.SET
    path: JsonPath
    value: ObservationJson


class RemoveKey(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EditKind.REMOVE] = EditKind.REMOVE
    path: JsonPath


class SpliceArray(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[EditKind.SPLICE] = EditKind.SPLICE
    path: JsonPath
    start: int = Field(ge=0)
    removed: int = Field(ge=0)
    added: ObservationJson


ObservationEdit = Annotated[
    SetValue | RemoveKey | SpliceArray, Field(discriminator="kind")
]


class ObservationSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: ObservationJson


class ObservationDelta(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    base: MessageId
    hops: int = Field(ge=1, le=MAX_OBSERVATION_HOPS)
    edits: tuple[ObservationEdit, ...] = Field(max_length=_MAX_EDITS)


ObservationWire = ObservationSnapshot | ObservationDelta


class StepObservationWires(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    namespace: ObservationWire
    runtime: ObservationWire


def _same(left: JsonValue, right: JsonValue) -> bool:
    if type(left) is not type(right) or left != right:
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return all(_same(value, right[key]) for key, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return all(_same(a, b) for a, b in zip(left, right, strict=True))
    return True


def _differences(
    before: JsonValue,
    after: JsonValue,
    path: tuple[str | int, ...],
    edits: list[ObservationEdit],
) -> None:
    if len(edits) > _MAX_EDITS or _same(before, after):
        return
    if len(path) < _MAX_PATH and isinstance(before, dict) and isinstance(after, dict):
        edits.extend(
            RemoveKey(path=(*path, key)) for key in sorted(before.keys() - after.keys())
        )
        for key, value in sorted(after.items()):
            if key in before:
                _differences(before[key], value, (*path, key), edits)
            else:
                edits.append(SetValue(path=(*path, key), value=value))
        return
    if isinstance(before, list) and isinstance(after, list):
        if len(path) < _MAX_PATH and len(before) == len(after):
            for index, (old, new) in enumerate(zip(before, after, strict=True)):
                _differences(old, new, (*path, index), edits)
            return
        start = 0
        while start < min(len(before), len(after)) and _same(
            before[start], after[start]
        ):
            start += 1
        stop = 0
        while stop < min(len(before), len(after)) - start and _same(
            before[-stop - 1], after[-stop - 1]
        ):
            stop += 1
        edits.append(
            SpliceArray(
                path=path,
                start=start,
                removed=len(before) - start - stop,
                added=after[start : len(after) - stop],
            )
        )
        return
    edits.append(SetValue(path=path, value=after))


def observation_wire(
    value: JsonValue, previous: tuple[MessageId, JsonValue, ObservationWire] | None
) -> ObservationWire:
    full = ObservationSnapshot(value=value)
    if previous is None:
        return full
    identity, before, encoding = previous
    hops = encoding.hops + 1 if isinstance(encoding, ObservationDelta) else 1
    if hops > MAX_OBSERVATION_HOPS or before is None or value is None:
        return full
    edits: list[ObservationEdit] = []
    _differences(before, value, (), edits)
    if len(edits) > _MAX_EDITS:
        return full
    proposed = ObservationDelta(base=identity, hops=hops, edits=tuple(edits))
    if len(canonical_model_json(proposed).encode()) >= len(
        canonical_model_json(full).encode()
    ):
        return full
    return proposed


def _apply_edit(
    root: JsonValue, path: tuple[str | int, ...], edit: ObservationEdit
) -> JsonValue:
    if not path:
        if isinstance(edit, SetValue):
            return edit.value
        if (
            isinstance(edit, SpliceArray)
            and isinstance(root, list)
            and isinstance(edit.added, list)
            and edit.start + edit.removed <= len(root)
        ):
            return [
                *root[: edit.start],
                *edit.added,
                *root[edit.start + edit.removed :],
            ]
        raise ValueError("Observation edit does not match its target")
    key, *rest = path
    remaining = tuple(rest)
    if isinstance(key, str) and isinstance(root, dict):
        updated = dict(root)
        if not remaining and isinstance(edit, RemoveKey):
            if key not in updated:
                raise ValueError("Observation edit removes a missing key")
            del updated[key]
        elif key in root or (not remaining and isinstance(edit, SetValue)):
            updated[key] = _apply_edit(root.get(key), remaining, edit)
        else:
            raise ValueError("Observation edit traverses a missing key")
        return updated
    if isinstance(key, int) and isinstance(root, list) and 0 <= key < len(root):
        return [*root[:key], _apply_edit(root[key], remaining, edit), *root[key + 1 :]]
    raise ValueError("Observation edit path does not match its base")


def decode_observation(
    encoding: ObservationWire, *, before: JsonValue, previous: ObservationWire | None
) -> JsonValue:
    if isinstance(encoding, ObservationSnapshot):
        return encoding.value
    if previous is None or before is None:
        raise ValueError("Observation delta has no eligible base")
    expected = previous.hops + 1 if isinstance(previous, ObservationDelta) else 1
    if encoding.hops != expected:
        raise ValueError("Observation delta hop count does not match its base")
    value = before
    for edit in encoding.edits:
        value = _apply_edit(value, edit.path, edit)
    return value
