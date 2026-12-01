"""The one status a control-plane call answers with.

`close`, `cancel`, `disconnect` and `unsubscribe` end something, so the state
they leave is the ending. One closed enum and one Shape state it once; every
handle that ends a session or an operation returns this instead of `None`.
"""

from __future__ import annotations

from enum import StrEnum

from perdura.abi.json import JsonObject
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


class ControlState(StrEnum):
    """What a control-plane call left behind."""

    CLOSED = "closed"
    CANCELLED = "cancelled"
    # What the call would stop had already ended: the caller lost a race or is
    # stopping it again, and is told so rather than shown a cancel that won.
    ALREADY_ENDED = "already_ended"
    DISCONNECTED = "disconnected"


class ControlStatus(BaseModel):
    """The frozen carrier of the ``ControlStatusDict`` Shape."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    status: ControlState


def control_status(state: ControlState) -> JsonObject:
    """The plain dict a control-plane call returns."""

    return _JSON_OBJECT_ADAPTER.validate_python(
        ControlStatus(status=state).model_dump(mode="json")
    )


CONTROL_STATUS_SHAPE: ShapeDoc = shape_doc_from_model(
    ControlStatus,
    name="ControlStatusDict",
    summary=(
        "What a close, cancel, disconnect or unsubscribe call left behind: "
        "closed, cancelled, already_ended (it had ended before this call) or "
        "disconnected."
    ),
    descriptions={"status": "The state the call left."},
    type_text={
        "status": "Literal['closed', 'cancelled', 'already_ended', 'disconnected']"
    },
)


__all__ = [
    "CONTROL_STATUS_SHAPE",
    "ControlState",
    "ControlStatus",
    "control_status",
]
