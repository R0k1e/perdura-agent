"""One message or input of the running Context, as a Tool reads it by its id."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.json import JsonObject, JsonValue
from pydantic import TypeAdapter

_RECORDS = TypeAdapter(list[JsonObject])
_OBJECT = TypeAdapter(JsonObject)


@dataclass(frozen=True, slots=True)
class VisibleMessage:
    """What the Context keeps of one message: who and when, and what it says."""

    meta: JsonObject
    gist: JsonValue


def visible_message(page: object) -> VisibleMessage | None:
    """What the exact record of one id says when it is a message, else None."""

    (record,) = _RECORDS.validate_python(_OBJECT.validate_python(page)["items"])
    if "unreadable" in record:
        raise ValueError(f"The record {record['ref']!r} is damaged")
    if "message" in record:
        meta = _OBJECT.validate_python(record["message"])
        content = _OBJECT.validate_python(meta.pop("content"))
        return VisibleMessage(meta, content.get("text", content))
    if "input" in record:
        said = _OBJECT.validate_python(record["input"])
        return VisibleMessage(
            {"message_id": record["ref"], "name": said["kind"]}, said["body"]
        )
    return None


__all__ = ["VisibleMessage", "visible_message"]
