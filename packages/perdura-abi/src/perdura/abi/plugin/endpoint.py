"""Semantic constructors over the canonical cross-boundary endpoint grammar."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.endpoint_identity import (
    CONTEXT_ENDPOINT_ROOT,
    EMAIL_ENDPOINT_ROOT,
    IM_ENDPOINT_ROOT,
    EndpointKind,
    ParsedEndpointId,
    parse_endpoint_id,
)
from perdura.primitive.identities import EndpointId as _EndpointId

DASHBOARD_PLATFORM = "dashboard"
DASHBOARD_CONNECTION = "default"
EMAIL_PLATFORM = "email"


@unique
class ImportedSpeakerRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


def context_endpoint_id(context_id: str) -> _EndpointId:
    normalized = _required_final(context_id, field="context_id")
    return _EndpointId(f"{CONTEXT_ENDPOINT_ROOT}{normalized}")


def im_session_endpoint_id(
    platform: str,
    connection: str,
    session: str,
) -> _EndpointId:
    normalized_platform = _required_segment(platform, field="platform")
    normalized_connection = _required_segment(connection, field="connection")
    normalized_session = _required_final(session, field="session")
    return _EndpointId(
        f"{IM_ENDPOINT_ROOT}{normalized_platform}"
        f":{normalized_connection}:{normalized_session}"
    )


def im_setup_person_endpoint_id(
    platform: str, connection: str, person: str
) -> _EndpointId:
    """A setup recipient identity, never the provider's conversation identity."""
    return im_session_endpoint_id(platform, connection, f"setup-person:{person}")


def email_endpoint_id(mailbox_address: str) -> _EndpointId:
    normalized = canonical_email_mailbox(mailbox_address)
    candidate = f"{EMAIL_ENDPOINT_ROOT}{normalized}"
    if parse_endpoint_id(candidate) is None:
        raise ValueError(
            "Email endpoint requires one canonical mailbox address; "
            f"mailbox_address={mailbox_address!r}"
        )
    return _EndpointId(candidate)


def dashboard_endpoint_id(task_id: str) -> _EndpointId:
    return im_session_endpoint_id(DASHBOARD_PLATFORM, DASHBOARD_CONNECTION, task_id)


def imported_speaker_endpoint_id(
    source: str,
    conversation: str,
    role: ImportedSpeakerRole,
) -> _EndpointId:
    normalized_source = _required_segment(source, field="source")
    normalized_conversation = _required_segment(
        conversation,
        field="conversation",
    )
    return _EndpointId(
        f"imported:{normalized_source}:{normalized_conversation}:{role.value}"
    )


def is_dashboard_endpoint_id(endpoint_id: str) -> bool:
    """Whether an identity names a Dashboard Endpoint, without knowing its Task.

    The inverse of ``dashboard_endpoint_id`` and stated beside it, so recognising
    one and constructing one cannot drift apart. Membership answers "who is in
    this Channel" as identities; this is what turns one of those back into
    "and that one is the human reader".
    """

    parsed = parse_endpoint_id(endpoint_id)
    if parsed is None:
        return False
    return (
        parsed.kind is EndpointKind.IM
        and parsed.platform == DASHBOARD_PLATFORM
        and parsed.connection == DASHBOARD_CONNECTION
    )


def _required_segment(value: str, *, field: str) -> str:
    normalized = value.strip()
    if not normalized or ":" in normalized:
        raise ValueError(
            "Communication endpoint segment must be non-empty and contain no colon; "
            f"field={field!r} value={value!r}"
        )
    return normalized


def _required_final(value: str, *, field: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(
            "Communication endpoint final segment must be non-empty; "
            f"field={field!r} value={value!r}"
        )
    return normalized


__all__ = [
    "DASHBOARD_CONNECTION",
    "DASHBOARD_PLATFORM",
    "EMAIL_PLATFORM",
    "EndpointKind",
    "ImportedSpeakerRole",
    "ParsedEndpointId",
    "context_endpoint_id",
    "dashboard_endpoint_id",
    "email_endpoint_id",
    "im_session_endpoint_id",
    "imported_speaker_endpoint_id",
    "is_dashboard_endpoint_id",
    "parse_endpoint_id",
]
