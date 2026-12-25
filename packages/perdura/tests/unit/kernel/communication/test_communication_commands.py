"""Which Messages a Channel takes, and whom a posted one is sent to."""

import re
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    channel_rows,
    endpoint_row,
    post,
)
from helpers.email_delivery import email_delivery_account, email_delivery_credentials
from helpers.row_commands import commit, refuse
from perdura.abi.plugin.email import EmailDeliveryRoute, EmailExecutionOwner
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    ImportedSpeakerRole,
    email_endpoint_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.channel_records import CommunicationTransitionError
from perdura.kernel.communication.history_import_commands import (
    ImportChannelHistory,
    ImportedHistoryMessage,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
)
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
)
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
)


async def test_a_dashboard_recipient_needs_no_send(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)

    assert await commit(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("hello", sender=AGENT),
        command_id="hello",
    ) == ("communication.message_posted",)
    await store.log.close()


def test_import_channel_history_validates_the_complete_identity_batch_first() -> None:
    with pytest.raises(ValueError, match="fact_message_ids"):
        ImportChannelHistory(
            channel_id=CONVERSATION,
            source="external",
            conversation="conversation-1",
            messages=(
                ImportedHistoryMessage(role=ImportedSpeakerRole.USER, content="first"),
                ImportedHistoryMessage(
                    role=ImportedSpeakerRole.ASSISTANT, content="last"
                ),
            ),
            fact_message_ids=(MessageId("only-one"),),
            occurred_at=OccurredAt(5.0),
        )


async def test_post_rejects_complete_batch_when_any_resource_is_unregistered(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db", *CONVERSATION_ROWS)
    attachments = tuple(
        ResourceAttachment(resource_id=ResourceId(name), name=f"{name}.svg")
        for name in ("absent", "missing")
    )

    before = await store.everything()

    with pytest.raises(CommandDecisionRefused) as refused:
        await store.run(
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post("qr", sender=AGENT, attachments=attachments),
            command_id="qr",
        )

    assert isinstance(refused.value.__cause__, ResourceNotRegistered)
    assert re.search(
        r"resource_id='absent'.*sender_endpoint_id='context:context-1'.*"
        r"resource_ids=\('absent', 'missing'\)",
        str(refused.value.__cause__),
    )
    assert await store.everything() == before
    await store.log.close()


async def test_post_rejects_non_member_and_invalid_reply_parent(
    tmp_path: Path,
) -> None:
    elsewhere = ChannelId("elsewhere")
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, *channel_rows(elsewhere, AGENT)
    )
    await commit(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("aside", sender=AGENT, channel_id=elsewhere),
        command_id="aside",
    )

    for data, match in (
        (
            post("outsider", channel_id=elsewhere),
            "sender membership required",
        ),
        (post("orphan", reply_to="missing"), "reply parent or cursor target"),
        (post("across", reply_to="aside"), "reply parent must belong to same channel"),
    ):
        await refuse(
            store,
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            data,
            error=CommunicationTransitionError,
            match=match,
        )
    await store.log.close()


async def test_one_email_envelope_requests_one_send(tmp_path: Path) -> None:
    mailboxes = tuple(
        email_endpoint_id(address)
        for address in ("ops@example.com", "one@example.com", "two@example.com")
    )
    team = ChannelId("team")
    store = await open_context_store(
        tmp_path / "domain.db",
        *CONVERSATION_ROWS,
        *(
            endpoint_row(
                CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=EmailEndpointDescriptor(
                        kind=EndpointKind.EMAIL,
                        mailbox_address=str(endpoint_id).removeprefix("email:"),
                    ),
                )
            )
            for endpoint_id in mailboxes
        ),
        *channel_rows(team, AGENT, *mailboxes),
    )
    account = email_delivery_account("sender@example.test")
    envelope = DirectDeliveryTarget(
        endpoint_id=mailboxes[0],
        provider_target=EmailDeliveryTarget(
            account=account,
            credential_selection=email_delivery_credentials(account),
            kind=DeliveryTargetKind.EMAIL,
            route=EmailDeliveryRoute(
                owner=IMProfileOwner.instance(),
                name="main",
                execution=EmailExecutionOwner(
                    context_id=ContextId(str(CONTEXT)), run_id=RunId("run")
                ),
            ),
            subject="Status",
            to_endpoint_ids=mailboxes[1:],
        ),
    )

    # The retry `commit` makes under the same id states and sends nothing more.
    assert await commit(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post("ready", sender=AGENT, channel_id=team, delivery_targets=(envelope,)),
        command_id="ready",
    ) == ("communication.message_posted", "syscall.requested")
    (send,) = await store.read(lambda rows: rows.all(OPERATION))
    assert send.delivery is not None
    assert send.delivery.endpoint_id == mailboxes[0]
    await store.log.close()


__all__: list[str] = []
