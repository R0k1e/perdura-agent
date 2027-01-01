"""Where a watched mail goes, and what has to exist before it can go there.

An IM Endpoint is the conversation, so IM ingress finds its destination by
asking which Channel that Endpoint is a member of. Email cannot be routed that
way: a subscription to a folder is not a conversation, and the Endpoint is the
correspondent — so the first message from a new correspondent would resolve
nothing, which is exactly the case a monitored mailbox exists for.

The binding decides instead. These drive the shared commit path with
a destination already resolved, which is what the email consumer supplies.
"""

from pathlib import Path

from helpers.stored_ingress import (
    StoredIngress,
    agent_posts,
    agent_sent,
    open_ingress,
    routed,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailAttachmentMeta,
    EmailEvent,
)
from perdura.abi.plugin.endpoint import email_endpoint_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_email_event,
)
from perdura.kernel.communication.channel_commands import ADD_MEMBER, AddChannelMember
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    EndpointKind,
    MessageAddressing,
    TextMessageContent,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.instance.gateways import GatewayProfile, GatewayProfileId
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import ChannelId, ContextId, OccurredAt

_CONTEXT = ContextId("context-1")
_CHANNEL = ChannelId("channel-operator-1")
_SENDER = "correspondent@example.test"


def _profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=GatewayProfileId("email:work"),
        owner=IMProfileOwner.instance(),
        platform="email",
        connection_name="work",
    )


def _event(
    *, uid: str = "7", in_reply_to: str = "", uidvalidity: str = "1"
) -> EmailEvent:
    return EmailEvent(
        imap_uid=uid,
        uidvalidity=uidvalidity,
        folder="INBOX",
        subject="deploy window",
        sender=EmailAddress(address=_SENDER, name="Correspondent"),
        size_bytes=1_204_000,
        attachments=(
            EmailAttachmentMeta(
                index=0,
                name="window.pdf",
                content_type="application/pdf",
                encoded_size_bytes=1_200_000,
            ),
        ),
        in_reply_to=in_reply_to,
    )


async def _runtime(
    tmp_path: Path, *, known_correspondent: bool = False
) -> StoredIngress:
    """One Context that watches a mailbox, and perhaps knows who writes to it."""

    known = (
        CommunicationEndpoint(
            endpoint_id=email_endpoint_id(_SENDER),
            descriptor=EmailEndpointDescriptor(
                kind=EndpointKind.EMAIL, mailbox_address=_SENDER
            ),
        ),
    )
    rows = routed(_CONTEXT, _CHANNEL, *(known if known_correspondent else ()))
    return await open_ingress(tmp_path, _profile(), {_CONTEXT: rows})


async def _deliver(runtime: StoredIngress, event: EmailEvent) -> None:
    envelope = normalize_email_event(
        _profile(),
        event,
        occurred_at=OccurredAt(10.0),
    )
    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_bound(envelope, context_id=_CONTEXT, channel_id=_CHANNEL)


def _named(runtime: StoredIngress, name: object) -> list[Command]:
    return [command for _context, command in runtime.submitted if command.name == name]


async def test_a_first_contact_reaches_the_bound_channel(
    tmp_path: Path,
) -> None:
    """Nobody has written from this address before; a mailbox exists for that."""

    runtime = await _runtime(tmp_path)

    await _deliver(runtime, _event())

    posted = PostCommunicationMessage.model_validate(
        _named(runtime, POST_MESSAGE)[0].data
    ).message
    assert posted.channel_id == _CHANNEL
    assert posted.sender_endpoint_id == email_endpoint_id(_SENDER)
    assert posted.addressing is MessageAddressing.DIRECTED
    await runtime.aclose()


async def test_a_watched_mail_message_states_what_deciding_to_read_needs(
    tmp_path: Path,
) -> None:
    """The watch fetched no body, so the Message carries the locator and header facts."""

    runtime = await _runtime(tmp_path)

    unread = "its To header names what is no address: nobody"
    event = _event(uid="42").model_copy(update={"unreadable": (unread,)})
    await _deliver(runtime, event)

    posted = PostCommunicationMessage.model_validate(
        _named(runtime, POST_MESSAGE)[0].data
    ).message
    assert isinstance(posted.content, TextMessageContent)
    text = posted.content.text
    for fact in (
        "INBOX",
        "42",
        "deploy window",
        "1204000",
        "window.pdf",
        "1200000",
        unread,
    ):
        assert fact in text
    await runtime.aclose()


async def test_a_recreated_mailbox_does_not_reuse_the_old_message_identity(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)
    await _deliver(runtime, _event(uidvalidity="1"))
    await _deliver(runtime, _event(uidvalidity="2"))
    commands = _named(runtime, POST_MESSAGE)
    assert len({command.command_id for command in commands}) == 2
    await runtime.aclose()


async def test_an_unknown_correspondent_is_established_before_the_message(
    tmp_path: Path,
) -> None:
    """The reducer refuses a sender that is not a member, so ordering is the contract."""

    runtime = await _runtime(tmp_path)

    await _deliver(runtime, _event())

    ordering = [command.name for _context, command in runtime.submitted]
    assert ordering == [REGISTER_ENDPOINT, ADD_MEMBER, POST_MESSAGE]
    registered = RegisterEndpoint.model_validate(
        _named(runtime, REGISTER_ENDPOINT)[0].data
    )
    assert registered.endpoint.descriptor.mailbox_address == _SENDER
    member = AddChannelMember.model_validate(_named(runtime, ADD_MEMBER)[0].data)
    assert member.channel_id == _CHANNEL
    await runtime.aclose()


async def test_a_known_correspondent_is_not_established_twice(
    tmp_path: Path,
) -> None:
    """Re-registering an endpoint or membership is a transition error, not a no-op."""

    runtime = await _runtime(tmp_path, known_correspondent=True)

    await _deliver(runtime, _event())

    assert [command.name for _context, command in runtime.submitted] == [POST_MESSAGE]
    await runtime.aclose()


async def test_the_same_mail_delivered_twice_is_one_message(tmp_path: Path) -> None:
    """Stable profile, folder, generation and UID identify redelivery."""

    runtime = await _runtime(tmp_path)

    await _deliver(runtime, _event())
    before = await runtime.contexts[_CONTEXT].store.everything()
    await _deliver(runtime, _event())

    assert await runtime.contexts[_CONTEXT].store.everything() == before
    assert len(_named(runtime, POST_MESSAGE)) == 1
    await runtime.aclose()


async def test_a_different_message_in_the_same_folder_is_a_different_identity(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, known_correspondent=True)

    await _deliver(runtime, _event(uid="7"))
    await _deliver(runtime, _event(uid="8"))

    posts = _named(runtime, POST_MESSAGE)
    assert posts[0].command_id != posts[1].command_id
    await runtime.aclose()


async def test_a_reply_to_the_agents_own_mail_finds_the_message_it_answers(
    tmp_path: Path,
) -> None:
    """Outbound email records its RFC message id, which is what a reply names."""

    runtime = await _runtime(tmp_path, known_correspondent=True)
    parent = await agent_posts(runtime, _CONTEXT, _CHANNEL, "canonical-parent-1")
    await agent_sent(
        runtime,
        _CONTEXT,
        email_endpoint_id(_SENDER),
        "<sent-1@perdura.test>",
        parent,
    )

    await _deliver(runtime, _event(in_reply_to="<sent-1@perdura.test>"))

    posted = PostCommunicationMessage.model_validate(
        _named(runtime, POST_MESSAGE)[0].data
    ).message
    assert posted.reply_to == parent
    await runtime.aclose()
