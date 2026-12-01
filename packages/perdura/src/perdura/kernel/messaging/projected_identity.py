"""Canonical identities for logical facts carried by physical Messages."""

from perdura.primitive.identities import MessageId


def projected_id(anchor: MessageId, kind: str, ordinal: int = 0) -> MessageId:
    return MessageId(f"p1:{anchor}:{kind}:{ordinal}")


def projected_slot(message_id: MessageId) -> tuple[MessageId, str, int] | None:
    if not message_id.startswith("p1:"):
        return None
    parts = message_id[3:].rsplit(":", maxsplit=2)
    if len(parts) != 3:
        return None
    anchor, kind, ordinal = parts
    if not anchor or anchor.startswith("p1:") or not kind:
        return None
    if not ordinal.isascii() or not ordinal.isdecimal() or len(ordinal) > 12:
        return None
    index = int(ordinal)
    if projected_id(MessageId(anchor), kind, index) != message_id:
        return None
    return MessageId(anchor), kind, index
