"""Behavior contract for the single Communication endpoint identity grammar."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    ImportedSpeakerRole,
    context_endpoint_id,
    dashboard_endpoint_id,
    email_endpoint_id,
    im_session_endpoint_id,
    imported_speaker_endpoint_id,
    parse_endpoint_id,
)
from perdura.primitive.identities import EndpointId
from pydantic import TypeAdapter, ValidationError

# Segment text that never contains the ':' delimiter (the grammar splits on ':').
_segment = st.text(
    alphabet=st.characters(blacklist_characters=":", blacklist_categories=("Cs",)),
    min_size=1,
    max_size=24,
).filter(lambda value: bool(value.strip()))
# A session is the final segment, so it MAY contain ':' and still round-trip.
_session = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",)),
    min_size=1,
    max_size=24,
).filter(lambda value: bool(value.strip()))


@given(context_id=_session)
def test_context_endpoint_round_trips(context_id: str) -> None:
    parsed = parse_endpoint_id(context_endpoint_id(context_id))
    assert parsed is not None
    assert parsed.kind is EndpointKind.CONTEXT
    assert parsed.context_id == context_id.strip()


@given(platform=_segment, connection=_segment, session=_session)
def test_im_session_round_trips(platform: str, connection: str, session: str) -> None:
    parsed = parse_endpoint_id(im_session_endpoint_id(platform, connection, session))
    assert parsed is not None
    assert parsed.kind is EndpointKind.IM
    assert parsed.platform == platform.strip()
    assert parsed.connection == connection.strip()
    assert parsed.session == session.strip()


def test_dashboard_is_an_im_session() -> None:
    endpoint_id = dashboard_endpoint_id("task-1")
    assert endpoint_id == "im:dashboard:default:task-1"
    parsed = parse_endpoint_id(endpoint_id)
    assert parsed is not None
    assert parsed.kind is EndpointKind.IM
    assert parsed.platform == "dashboard"
    assert parsed.session == "task-1"


@given(source=_segment, conversation=_segment)
@pytest.mark.parametrize("role", tuple(ImportedSpeakerRole))
def test_imported_speaker_endpoint_round_trips(
    source: str,
    conversation: str,
    role: ImportedSpeakerRole,
) -> None:
    endpoint_id = imported_speaker_endpoint_id(source, conversation, role)
    parsed = parse_endpoint_id(endpoint_id)

    assert parsed is not None
    assert parsed.kind is EndpointKind.IMPORTED
    assert parsed.source == source.strip()
    assert parsed.conversation == conversation.strip()
    assert parsed.speaker_role == role.value


@given(
    local=st.lists(
        st.from_regex(r"[A-Za-z0-9][A-Za-z0-9_+-]{0,8}", fullmatch=True),
        min_size=1,
        max_size=3,
    ).map(".".join),
    domain=st.lists(
        st.from_regex(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,8}[A-Za-z0-9])?", fullmatch=True),
        min_size=1,
        max_size=3,
    ).map(".".join),
)
def test_email_endpoint_round_trips_as_canonical_mailbox(
    local: str, domain: str
) -> None:
    endpoint_id = email_endpoint_id(f" {local}@{domain} ")
    assert endpoint_id == f"email:{local}@{domain}".casefold()
    parsed = parse_endpoint_id(endpoint_id)
    assert parsed is not None
    assert parsed.kind is EndpointKind.EMAIL
    assert parsed.mailbox_address == f"{local}@{domain}".casefold()


@pytest.mark.parametrize(
    "mailbox",
    (
        "",
        "missing-at",
        " @example.com ",
        "0@0.",
        "local..part@example.test",
        "local@one..test",
    ),
)
def test_email_endpoint_rejects_invalid_mailbox(mailbox: str) -> None:
    with pytest.raises(ValueError):
        email_endpoint_id(mailbox)


def test_noncanonical_email_endpoint_does_not_parse() -> None:
    assert parse_endpoint_id("email:Ops@Example.com") is None


@pytest.mark.parametrize(
    "endpoint_id",
    ("email:noatsign", "email:two@at@signs", "email:@example.com", "email:local@"),
)
def test_endpoint_id_validation_agrees_with_the_canonical_parser(
    endpoint_id: str,
) -> None:
    """``EndpointId`` accepts exactly the text ``parse_endpoint_id`` decodes.

    Any text the parser cannot decode must be refused where it would enter a
    model, otherwise an endpoint identity exists that no consumer can read.
    """
    assert parse_endpoint_id(endpoint_id) is None

    with pytest.raises(ValidationError, match="EndpointId"):
        TypeAdapter(EndpointId).validate_python(endpoint_id)

    with pytest.raises(ValidationError, match="EndpointId"):
        EndpointMessageSource(
            kind=MessageSourceKind.ENDPOINT,
            endpoint_id=EndpointId(endpoint_id),
        )


@pytest.mark.parametrize(
    ("constructor", "arguments", "expected"),
    (
        (context_endpoint_id, (" task-1 ",), "context:task-1"),
        (
            im_session_endpoint_id,
            (" telegram ", " main ", " chat:1 "),
            "im:telegram:main:chat:1",
        ),
    ),
)
def test_endpoint_constructors_normalize_outer_whitespace_deterministically(
    constructor: Callable[..., EndpointId],
    arguments: tuple[str, ...],
    expected: str,
) -> None:
    assert constructor(*arguments) == expected


@pytest.mark.parametrize(
    ("constructor", "arguments"),
    (
        (context_endpoint_id, (" ",)),
        (im_session_endpoint_id, ("telegram:bot", "main", "chat-1")),
        (im_session_endpoint_id, ("telegram", " ", "chat-1")),
        (im_session_endpoint_id, ("telegram", "main", " ")),
    ),
)
def test_endpoint_constructors_reject_noncanonical_segments(
    constructor: Callable[..., EndpointId],
    arguments: tuple[str, ...],
) -> None:
    with pytest.raises(ValueError, match="field="):
        constructor(*arguments)


@given(
    raw=st.text(max_size=40).filter(
        lambda s: not s.startswith(("context:", "task:", "im:", "email:", "imported:"))
    )
)
def test_unknown_prefixes_do_not_parse(raw: str) -> None:
    assert parse_endpoint_id(raw) is None


def test_malformed_im_ids_reject() -> None:
    assert parse_endpoint_id("im:") is None
    assert parse_endpoint_id("im:feishu") is None
    assert parse_endpoint_id("im:feishu:") is None
    assert parse_endpoint_id("im::conn") is None
    assert parse_endpoint_id("task:") is None


@pytest.mark.parametrize(
    "endpoint_id",
    (
        "imported:",
        "imported:external",
        "imported:external:conversation",
        "imported:external:conversation:tool",
        "imported::conversation:user",
        "imported:external::assistant",
    ),
)
def test_malformed_imported_speaker_ids_reject(endpoint_id: str) -> None:
    assert parse_endpoint_id(endpoint_id) is None


@pytest.mark.parametrize(
    "removed_prefix",
    ("im-session:feishu:main:chat-7", "im-endpoint:dashboard:default:task-1"),
)
def test_removed_im_prefixes_are_rejected(removed_prefix: str) -> None:
    assert parse_endpoint_id(removed_prefix) is None


@given(
    prefix=st.sampled_from(("im-session:", "im-endpoint:")),
    suffix=st.text(max_size=40),
)
def test_removed_im_prefix_families_never_parse(prefix: str, suffix: str) -> None:
    assert parse_endpoint_id(f"{prefix}{suffix}") is None
