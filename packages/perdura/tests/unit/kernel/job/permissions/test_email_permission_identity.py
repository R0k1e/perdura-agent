"""Mail transport routes and permission objects share one parsed mailbox."""

import pytest
from perdura.abi.plugin.email import EmailAddress
from perdura.abi.plugin.endpoint import email_endpoint_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.endpoint_identity import parse_endpoint_id
from perdura.primitive.identities import ContextId, InstanceId
from pydantic import ValidationError


@pytest.mark.parametrize(
    "raw,expected",
    (
        ("Alice <BLOCKED@EXAMPLE.COM>", "blocked@example.com"),
        ("Local@BÜCHER.Example", "local@xn--bcher-kva.example"),
        ("STRAẞE@Example.Test", "straße@example.test"),
        ('"a@b"@EXAMPLE.COM', '"a@b"@example.com'),
    ),
)
def test_transport_and_authority_use_the_same_single_mailbox(raw, expected) -> None:
    address = EmailAddress(address=raw)
    assert address.address == expected
    endpoint = parse_endpoint_id(email_endpoint_id(raw))
    assert endpoint is not None
    assert endpoint.mailbox_address == expected


@pytest.mark.parametrize(
    "raw",
    (
        "one@example.test, two@example.test",
        "bare-name",
        "",
        "one@example.test\r\nBcc: other@example.test",
    ),
)
def test_ambiguous_or_invalid_recipient_spelling_is_refused(raw) -> None:
    with pytest.raises(ValueError):
        canonical_email_mailbox(raw)


def test_counterpart_inputs_cannot_keep_display_text_as_an_authority_key() -> None:
    account = MessagingAccountPermissionObject(
        instance_id=InstanceId("local"),
        owner=IMProfileOwner.context(ContextId("owner")),
        platform="email",
        profile_name="main",
        account_identity="sender@example.test",
        service_identity="mail-service",
    )
    with pytest.raises(ValidationError):
        MessagingCounterpartPermissionObject(
            instance_id=account.instance_id,
            account=account,
            counterpart_kind=MessagingCounterpartKind.EMAIL,
            counterpart_id="Alice <blocked@example.com>",
        )


def test_unicode_local_parts_never_acquire_casefold_equivalence() -> None:
    unicode_mailbox = EmailAddress(address="STRAẞE@example.test")
    ascii_mailbox = EmailAddress(address="STRASSE@example.test")
    assert unicode_mailbox.address == "straße@example.test"
    assert ascii_mailbox.address == "strasse@example.test"
    assert email_endpoint_id(unicode_mailbox.address) != email_endpoint_id(
        ascii_mailbox.address
    )
