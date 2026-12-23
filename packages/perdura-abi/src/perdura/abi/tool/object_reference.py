"""The id a parameter that takes an object reads from a Handle or an id string."""

from __future__ import annotations

from perdura.abi.execution.current_context import get_sandbox_ctx_optional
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


async def read_current_fields(handle: BaseHandle, object_id: str) -> bool:
    """Refresh *handle*'s state fields from the Host's current answer for *object_id*.

    Return False where no Host serves this call, so the Handle keeps the
    fields it last received.
    """

    ctx = get_sandbox_ctx_optional()
    if ctx is None or ctx.run_id is not None:
        return False
    current = ResolvedObject.model_validate(
        await ctx.sys_call(OBJECT_GET, {"object_id": object_id})
    )
    handle_cls = type(handle)
    if current.handle_type != handle_cls.contract.handle_type:
        raise ValueError(
            f"{handle_cls.contract.handle_type}.state: {object_id!r} now resolves "
            f"to a {current.handle_type}"
        )
    fresh = handle_cls.model_validate(
        {**handle.model_dump(mode="json"), **current.fields}
    )
    for name in current.fields:
        field = handle_cls.model_fields.get(name)
        # Frozen fields, identity among them, never change for one object.
        if field is not None and field.frozen is not True:
            setattr(handle, name, getattr(fresh, name))
    return True


__all__ = [
    "OBJECT_GET",
    "ObjectGetRequest",
    "ResolvedObject",
    "read_current_fields",
    "waited_identity",
]
