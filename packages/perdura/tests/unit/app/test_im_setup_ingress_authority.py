"""A setup person's incoming message retains the actual transport authority."""

from pathlib import Path

import pytest
from helpers.im_setup_ingress import (
    SETUP_PERSON,
    SETUP_PRINCIPAL,
    SETUP_SERVICE,
    waiting_setup,
)
from perdura.abi.plugin.endpoint import im_setup_person_endpoint_id, parse_endpoint_id
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMEvent,
    InboundEventRefused,
)
from perdura.kernel.communication.models import ImEndpointDescriptor, TextMessageContent


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("source", "accepted"),
    [
        (None, False),
        (
            IMAccountPermissionIdentity(
                principal="replacement-bot", service=SETUP_SERVICE
            ),
            False,
        ),
        (
            IMAccountPermissionIdentity(
                principal=SETUP_PRINCIPAL, service="https://other.example.test"
            ),
            False,
        ),
        (
            IMAccountPermissionIdentity(
                principal=SETUP_PRINCIPAL, service=SETUP_SERVICE
            ),
            True,
        ),
    ],
)
async def test_first_setup_message_requires_the_exact_authenticated_source(
    tmp_path: Path, source: IMAccountPermissionIdentity | None, accepted: bool
) -> None:
    async with waiting_setup(tmp_path) as (runtime, ingress, profile):
        event = IMEvent(
            chat_id="actual-conversation",
            sender_id=SETUP_PERSON,
            sender_name="Person",
            text="A first incoming message.",
            message_id="first-message",
            chat_type=IMChatType.DIRECT,
            source_account_identity=source,
            raw={},
        )
        if accepted:
            result = await ingress.ingest_provider_event(profile, event)
            assert result is not None and result.route_count == 1
        else:
            # This Context-only fixture has no canonical profile custody authority.
            with pytest.raises(InboundEventRefused):
                await ingress.ingest_provider_event(profile, event)
        view = await runtime.view()
        received = [
            message
            for message in view.messages
            if isinstance(message.content, TextMessageContent)
            and message.content.text == event.text
        ]
        assert len(received) == int(accepted)
        bound = [
            row.endpoint.descriptor
            for row in view.endpoints
            if isinstance(row.endpoint.descriptor, ImEndpointDescriptor)
            and row.endpoint.descriptor.session == event.chat_id
        ]
        assert len(bound) == int(accepted)
        if accepted:
            assert bound[0].setup_account is not None
            assert bound[0].setup_account.account_identity == SETUP_PRINCIPAL
            assert bound[0].setup_account.service_identity == SETUP_SERVICE


@pytest.mark.anyio
async def test_a_setup_recipient_is_not_an_inbound_conversation_route(
    tmp_path: Path,
) -> None:
    async with waiting_setup(tmp_path) as (runtime, ingress, profile):
        parsed = parse_endpoint_id(
            im_setup_person_endpoint_id(
                profile.platform, profile.connection_name, SETUP_PERSON
            )
        )
        assert parsed is not None and parsed.session
        event = IMEvent(
            chat_id=parsed.session,
            sender_id="unrelated-person",
            sender_name="Other person",
            text="An unrelated incoming message.",
            message_id="unrelated-message",
            chat_type=IMChatType.DIRECT,
            source_account_identity=IMAccountPermissionIdentity(
                principal=SETUP_PRINCIPAL, service=SETUP_SERVICE
            ),
            raw={},
        )
        with pytest.raises(InboundEventRefused):
            await ingress.ingest_provider_event(profile, event)
        assert not any(
            isinstance(message.content, TextMessageContent)
            and message.content.text == event.text
            for message in (await runtime.view()).messages
        )
