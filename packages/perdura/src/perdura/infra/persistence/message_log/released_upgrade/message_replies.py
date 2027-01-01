"""State for a released Message that a reply here does not reach its author.

A new Message says so itself, as whoever took it in stated. A released one says
only who wrote it, so the kind of its author decides here, once. The text of a
released mail names its folder and its UID.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.endpoint import (
    EndpointKind,
    ImportedSpeakerRole,
    parse_endpoint_id,
)
from perdura.kernel.communication.history_import_commands import imported_author
from perdura.kernel.communication.models import UnreachedAuthor
from pydantic import JsonValue


def with_unreached_author(message: Mapping[str, JsonValue]) -> Mapping[str, JsonValue]:
    """The stored fields of a released Message, with its author if unreached."""

    author = parse_endpoint_id(str(message["sender_endpoint_id"]))
    if author is None:
        return message
    if author.kind is EndpointKind.EMAIL:
        unreached = UnreachedAuthor(
            name=author.mailbox_address,
            way="open the mail as its text says and await message.reply(body=...) "
            "on it",
        )
    elif author.kind is EndpointKind.IMPORTED:
        unreached = imported_author(
            ImportedSpeakerRole(author.speaker_role), author.conversation
        )
    else:
        return message
    return {**message, "unreached_author": unreached.model_dump(mode="json")}


__all__ = ["with_unreached_author"]
