"""The single canonical grammar for cross-boundary endpoint identities."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.primitive.email_identity import canonical_email_mailbox
from pydantic import BaseModel, ConfigDict

CONTEXT_ENDPOINT_ROOT = "context:"
TASK_ENDPOINT_ROOT = "task:"
IM_ENDPOINT_ROOT = "im:"
EMAIL_ENDPOINT_ROOT = "email:"
IMPORTED_ENDPOINT_ROOT = "imported:"


@unique
class EndpointKind(StrEnum):
    CONTEXT = "context"
    TASK = "task"
    IM = "im"
    EMAIL = "email"
    IMPORTED = "imported"


class ParsedEndpointId(BaseModel):
    """Typed decomposition of one canonical endpoint identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: EndpointKind
    context_id: str = ""
    task_id: str = ""
    platform: str = ""
    connection: str = ""
    session: str = ""
    mailbox_address: str = ""
    source: str = ""
    conversation: str = ""
    speaker_role: str = ""


def parse_endpoint_id(endpoint_id: str) -> ParsedEndpointId | None:
    if endpoint_id.startswith(CONTEXT_ENDPOINT_ROOT):
        context_id = endpoint_id.removeprefix(CONTEXT_ENDPOINT_ROOT)
        if not context_id or context_id != context_id.strip():
            return None
        return ParsedEndpointId(kind=EndpointKind.CONTEXT, context_id=context_id)
    if endpoint_id.startswith(TASK_ENDPOINT_ROOT):
        task_id = endpoint_id.removeprefix(TASK_ENDPOINT_ROOT)
        if not task_id or task_id != task_id.strip():
            return None
        return ParsedEndpointId(kind=EndpointKind.TASK, task_id=task_id)
    if endpoint_id.startswith(IMPORTED_ENDPOINT_ROOT):
        suffix = endpoint_id.removeprefix(IMPORTED_ENDPOINT_ROOT)
        parts = suffix.split(":")
        if len(parts) != 3:
            return None
        source, conversation, speaker_role = parts
        if (
            not _is_canonical_segment(source)
            or not _is_canonical_segment(conversation)
            or speaker_role not in {"user", "assistant"}
        ):
            return None
        return ParsedEndpointId(
            kind=EndpointKind.IMPORTED,
            source=source,
            conversation=conversation,
            speaker_role=speaker_role,
        )
    if endpoint_id.startswith(EMAIL_ENDPOINT_ROOT):
        mailbox_address = endpoint_id.removeprefix(EMAIL_ENDPOINT_ROOT)
        try:
            canonical = canonical_email_mailbox(mailbox_address)
        except ValueError:
            return None
        if mailbox_address == canonical:
            return ParsedEndpointId(kind=EndpointKind.EMAIL, mailbox_address=canonical)
        return None
    if not endpoint_id.startswith(IM_ENDPOINT_ROOT):
        return None
    suffix = endpoint_id.removeprefix(IM_ENDPOINT_ROOT)
    parts = suffix.split(":", 2)
    if len(parts) == 2:
        platform, connection = parts
        if not _is_canonical_segment(platform):
            return None
        if not _is_canonical_segment(connection):
            return None
        return ParsedEndpointId(
            kind=EndpointKind.IM,
            platform=platform,
            connection=connection,
        )
    if len(parts) != 3:
        return None
    platform, connection, session = parts
    if (
        not _is_canonical_segment(platform)
        or not _is_canonical_segment(connection)
        or not session
        or session != session.strip()
    ):
        return None
    return ParsedEndpointId(
        kind=EndpointKind.IM,
        platform=platform,
        connection=connection,
        session=session,
    )


def require_canonical_endpoint_text(value: object) -> str:
    """Return endpoint text the canonical grammar decodes, or reject it."""
    if not isinstance(value, str):
        raise ValueError(
            "EndpointId requires canonical string input; "
            f"received_type={type(value).__qualname__}"
        )
    if parse_endpoint_id(value) is None:
        raise ValueError(
            f"EndpointId must be text parse_endpoint_id decodes; value={value!r}"
        )
    return value


def _is_canonical_segment(value: str) -> bool:
    return bool(value) and value == value.strip() and ":" not in value


__all__ = [
    "CONTEXT_ENDPOINT_ROOT",
    "EMAIL_ENDPOINT_ROOT",
    "IMPORTED_ENDPOINT_ROOT",
    "IM_ENDPOINT_ROOT",
    "TASK_ENDPOINT_ROOT",
    "EndpointKind",
    "ParsedEndpointId",
    "parse_endpoint_id",
    "require_canonical_endpoint_text",
]
