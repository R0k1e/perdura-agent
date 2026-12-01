"""Structured message-name identity shared by producers and projections."""

from __future__ import annotations

from typing import NewType

MessageName = NewType("MessageName", str)


def parse_message_name(raw: str) -> MessageName:
    """Validate and return one structured ``domain.name`` message name."""

    normalized = raw.strip()
    domain, separator, name = normalized.partition(".")
    if not separator or not domain or not name:
        raise ValueError(
            "parse_message_name: expected non-empty 'domain.name'; "
            f"received raw={raw!r} normalized={normalized!r}"
        )
    if any(part.strip() != part or not part for part in normalized.split(".")):
        raise ValueError(
            "parse_message_name: segments must be non-empty and trimmed; "
            f"received normalized={normalized!r}"
        )
    return MessageName(normalized)


__all__ = ["MessageName", "parse_message_name"]
