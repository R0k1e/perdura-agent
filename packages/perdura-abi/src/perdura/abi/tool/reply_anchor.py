"""Single normalization boundary for canonical Message reply anchors."""

from __future__ import annotations

from perdura.abi.notice.message_transform import (
    AgentVisibleMessageCarrier,
    MailboxItemKind,
    mailbox_item_kind,
)
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import HandleSpec, ReplyAnchorProtocol


def is_reply_anchor_target(value: object) -> bool:
    """Whether ``value`` is one ReplyAnchorHandle: protocol Handle or mailbox item."""

    if isinstance(value, BaseHandle):
        spec = getattr(type(value), "contract", None)
        return isinstance(spec, HandleSpec) and any(
            isinstance(protocol, ReplyAnchorProtocol) for protocol in spec.protocols
        )
    if isinstance(value, AgentVisibleMessageCarrier):
        return mailbox_item_kind(str(value.meta["name"])) is MailboxItemKind.MESSAGE
    return False


def reply_anchor_message_id(value: object) -> str:
    """Return one canonical MessageId from an explicitly capable public value."""

    if isinstance(value, BaseHandle):
        spec = getattr(type(value), "contract", None)
        if not isinstance(spec, HandleSpec) or not any(
            isinstance(protocol, ReplyAnchorProtocol) for protocol in spec.protocols
        ):
            raise ValueError(
                "wait requires a Handle declaring ReplyAnchorProtocol or one "
                "communication mailbox item; this Handle declares neither."
            )
        identity = value.identity_data()
        message_id = identity.get("message_id")
        if not isinstance(message_id, str) or not message_id:
            raise ValueError(
                "This Handle carries no message to reply to, so it cannot anchor "
                "a reply."
            )
        return message_id
    if isinstance(value, AgentVisibleMessageCarrier):
        if mailbox_item_kind(str(value.meta["name"])) is MailboxItemKind.RECORD:
            raise ValueError(
                "wait needs a message; this mailbox item is a record, "
                f"name={value.meta['name']!r}"
            )
        return str(value.meta["message_id"])
    raise ValueError(
        "wait requires a Handle declaring ReplyAnchorProtocol or one "
        "communication mailbox item; bare strings, MessageIds, dictionaries, "
        "and unrelated values are rejected."
    )


__all__ = ["is_reply_anchor_target", "reply_anchor_message_id"]
