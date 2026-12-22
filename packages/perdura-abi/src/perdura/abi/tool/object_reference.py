"""The id a parameter that takes an object reads from a Handle or an id string."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.tool.handle import BaseHandle
from pydantic import BaseModel, ConfigDict, Field

OBJECT_GET = "me.get"
"""The one Host read that resolves an object id to the Handle that names it."""


class ObjectGetRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    object_id: str = Field(min_length=1)


class ResolvedObject(BaseModel):
    """The Handle type and fields one object id resolves to."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handle_type: str = Field(min_length=1)
    fields: JsonObject


# The identity fields that name an object across the Agent surface, in the
# order a Handle carrying several is read: the message a card or a sent
# message is, the Operation an external call is, then a WorkItem.
_OBJECT_IDENTITY_FIELDS = ("message_id", "operation_id", "work_item_id")


def waited_identity(value: object) -> str:
    """The id of a Handle or of an id string given where an object is taken."""

    if isinstance(value, str) and value:
        return value
    if isinstance(value, BaseHandle):
        identity = value.identity_data()
        for name in _OBJECT_IDENTITY_FIELDS:
            named = identity.get(name)
            if isinstance(named, str) and named:
                return named
    raise TypeError(
        "Pass a Handle of something that ends (a card, a sent message, an "
        "Operation, a WorkItem) or its id"
    )


__all__ = ["OBJECT_GET", "ObjectGetRequest", "ResolvedObject", "waited_identity"]
