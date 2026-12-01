"""Request UI routing guide owned by the builtin plugin package."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    MailboxItemKind,
    mailbox_item_kind,
)
from perdura.abi.tool.documentation_snapshot import render_next_calls_guide

REQUEST_UI_PRODUCT_MESSAGE = "Request UI: create a per-job UI for this task."
# REQUEST-UI-001: the deterministic, case-insensitive marker every per-job-UI
# request carries -- the exact Dashboard wire message contains it verbatim,
# and it also fires for an ordinary sentence asking for the same thing in the
# user's own words. A pure substring match over the message text; no
# model-authored classification is introduced.
REQUEST_UI_MARKER = "per-job ui"
# MBX-002/MBX-009: the guide hand-writes no signature and names no Handle
# variable the Agent's namespace does not hold. The call is rendered from the
# live catalog through render_next_calls_guide; the plugin-authoring Skill body itself
# states the WorkItem workflow once activated, so this guide's only job is naming the
# one real next call.
_REQUEST_UI_AUTHORING_REASON = (
    "This message requests an interface; the plugin-authoring Skill explains "
    "how to create it in this workspace."
)


@runtime_checkable
class _TextContent(Protocol):
    text: str


@runtime_checkable
class _PostedMessage(Protocol):
    content: object


def request_ui_authoring_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Route any per-job-UI request -- the wire command or an ordinary ask.

    A deterministic, case-insensitive substring match over the message text
    (REQUEST_UI_MARKER), not an exact-equality check against the Dashboard's
    wire constant: a user typing the same request in their own words reaches
    the same guide the Dashboard button does. Renders one line via
    ``render_next_calls_guide`` naming the real, live ``skill.activate``
    contract rather than a hand-authored copy of it.
    """

    if mailbox_item_kind(message.meta.name) is MailboxItemKind.RECORD:
        return ()
    payload = message.data
    if not isinstance(payload, _PostedMessage):
        return ()
    content = payload.content
    if not isinstance(content, _TextContent):
        return ()
    if REQUEST_UI_MARKER not in content.text.casefold():
        return ()
    return render_next_calls_guide(
        context.tool_docs_snapshot,
        _REQUEST_UI_AUTHORING_REASON,
        ("skill.activate",),
    )


__all__ = [
    "REQUEST_UI_MARKER",
    "REQUEST_UI_PRODUCT_MESSAGE",
    "request_ui_authoring_guide",
]
