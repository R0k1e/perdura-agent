"""The state an email mutation leaves, as plain dicts and key descriptions.

``mark_read`` returns the message's Handle state, read from the Handle's own
projection; its Shape, ``EmailMessageHandleStateDict``, is derived from that
projection (``perdura.abi.tool.projection_shape.handle_state_shape``) and the
descriptions below document its keys. ``move``, ``attach`` and ``detach``
return the dicts below instead of `None`. Each is
built from what the handle knows after the kernel result was applied; none
carries the kernel's binding id or claims a destination uid, because the
adapter reports neither.
"""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.tool.shape_documentation import ShapeDoc, shape_doc_from_model
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)

EMAIL_MESSAGE_STATE_FIELD_DESCRIPTIONS: tuple[tuple[str, str], ...] = (
    ("account_name", "The connected account the message belongs to."),
    ("folder", "The folder the message is in."),
    ("subject", "The subject, when it has one."),
    ("received_at", "When the message was received, when known."),
    ("unread", "Whether the message is still unread; false after mark_read()."),
)
EMAIL_MESSAGE_ALWAYS_PRESENT: tuple[str, ...] = ("account_name", "unread")


class EmailMessageMoved(BaseModel):
    """The frozen carrier of the ``EmailMessageMovedDict`` Shape."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    from_folder: str
    to_folder: str


class EmailAccountBinding(BaseModel):
    """The frozen carrier of the ``EmailAccountBindingDict`` Shape."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account: str
    attached: bool


def _plain(model: BaseModel) -> JsonObject:
    return _JSON_OBJECT_ADAPTER.validate_python(model.model_dump(mode="json"))


def email_message_moved(*, from_folder: str, to_folder: str) -> JsonObject:
    return _plain(EmailMessageMoved(from_folder=from_folder, to_folder=to_folder))


def email_account_binding(*, account: str, attached: bool) -> JsonObject:
    return _plain(EmailAccountBinding(account=account, attached=attached))


EMAIL_MESSAGE_MOVED_SHAPE: ShapeDoc = shape_doc_from_model(
    EmailMessageMoved,
    name="EmailMessageMovedDict",
    summary=(
        "Where move() took a message from and to. It names no uid: the mail "
        "adapter reports none for the destination."
    ),
    descriptions={
        "from_folder": "The folder the message was in.",
        "to_folder": "The folder it is in now.",
    },
    type_text={"from_folder": "str", "to_folder": "str"},
)

EMAIL_ACCOUNT_BINDING_SHAPE: ShapeDoc = shape_doc_from_model(
    EmailAccountBinding,
    name="EmailAccountBindingDict",
    summary=(
        "Whether the account is attached to the current task, so that new mail "
        "wakes it, after attach() or detach()."
    ),
    descriptions={
        "account": "The connected account's name.",
        "attached": "True after attach(); false after detach(), bound or not.",
    },
    type_text={"account": "str", "attached": "bool"},
)


__all__ = [
    "EMAIL_ACCOUNT_BINDING_SHAPE",
    "EMAIL_MESSAGE_ALWAYS_PRESENT",
    "EMAIL_MESSAGE_MOVED_SHAPE",
    "EMAIL_MESSAGE_STATE_FIELD_DESCRIPTIONS",
    "EmailAccountBinding",
    "EmailMessageMoved",
    "email_account_binding",
    "email_message_moved",
]
