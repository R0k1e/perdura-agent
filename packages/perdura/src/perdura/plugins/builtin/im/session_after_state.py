"""The attachment an IM session attach or detach leaves.

Read from the handle after the kernel result was applied, so it cannot
disagree with the handle's own projected `status`. It carries no channel or
owner identifier: the handle keeps those privately for `send()`.
"""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


class IMSessionAttachment(BaseModel):
    """The frozen carrier of the ``IMSessionAttachmentDict`` Shape."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    attached: bool
    status: str


def im_session_attachment(*, attached: bool, status: str) -> JsonObject:
    return _JSON_OBJECT_ADAPTER.validate_python(
        IMSessionAttachment(attached=attached, status=status).model_dump(mode="json")
    )


IM_SESSION_ATTACHMENT_SHAPE: ShapeDoc = shape_doc_from_model(
    IMSessionAttachment,
    name="IMSessionAttachmentDict",
    summary="Whether an IM session is attached to the current task, and its status.",
    descriptions={
        "attached": "True after attach(), false after detach().",
        "status": "The session's status, as the handle projects it.",
    },
    type_text={"attached": "bool", "status": "str"},
)


__all__ = [
    "IM_SESSION_ATTACHMENT_SHAPE",
    "IMSessionAttachment",
    "im_session_attachment",
]
