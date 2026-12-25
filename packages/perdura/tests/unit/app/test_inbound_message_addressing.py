"""Whether an inbound Message is directed, separately from whether it exists.

Ingress answers two questions that used to be one. `ingress_rejection_reason`
decides whether a provider event may become a canonical Message at all, and one
`MessageAddressing` fact on the posted Message decides whether it addresses a
Context. A group message the Agent was not addressed in is recorded as Channel
history and does not interrupt the Agent; everything else behaves as before.

These drive `CommunicationIngressService` because that is where the decision is
made. Whether each provider reports a mention correctly is a separate contract,
owned by that provider's parser tests.
"""

from pathlib import Path

import pytest
from helpers.conversation_rows import code_call
from helpers.im_delivery import prepared_im_delivery_binding
from helpers.message_sends import message_send
from helpers.stored_ingress import (
    StoredIngress,
    agent_posts,
    agent_sent,
    open_ingress,
    routed,
)
from loguru import logger
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMEvent,
    IMRole,
    InboundEventRefusalKind,
    InboundEventRefused,
    gateway_profile_id,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.gateway_ingress_use_cases import CommunicationIngressService
from perdura.kernel.communication.channel_rows import endpoint_row, is_member
from perdura.kernel.communication.message_commands import PostCommunicationMessage
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    MessageAddressing,
    PostedCommunicationMessage,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceKind,
)
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.delivery.models import GreetedActivation
from perdura.kernel.instance.gateways import GatewayProfile
from perdura.primitive.identities import ChannelId, ContextId

_CONTEXT = ContextId("context-1")
_CHANNEL = ChannelId("channel-1")
_ENDPOINT = im_session_endpoint_id("telegram", "main", "chat-1")


def _profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=gateway_profile_id(
            IMProfileOwner.context(_CONTEXT), "telegram", "main"
        ),
        owner=IMProfileOwner.context(_CONTEXT),
        platform="telegram",
        connection_name="main",
    )


async def _runtime(tmp_path: Path, *, routes: bool = True) -> StoredIngress:
    """One Context whose IM Endpoint is a member of the chat's Channel."""

    owner = _profile().owner
    chat = CommunicationEndpoint(
        endpoint_id=_ENDPOINT,
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform="telegram",
            connection="main",
            name="main",
            session="chat-1",
            owner_context_id=_CONTEXT,
            profile_id=_profile().profile_id,
            profile_owner=owner,
            setup_account=prepared_im_delivery_binding(
                owner=owner,
                platform="telegram",
                name="main",
                identity=IMAccountPermissionIdentity(
                    principal="addressing-fixture-bot",
                    service="https://telegram.example.test",
                ),
            ).account,
        ),
    )
    rows = routed(_CONTEXT, _CHANNEL, *((chat,) if routes else ()))
    return await open_ingress(tmp_path, _profile(), {_CONTEXT: rows})


def _event(
    *,
    chat_type: IMChatType = IMChatType.GROUP,
    mentions_agent: bool | None = False,
    reply_to_message_id: str = "",
    text: str = "when is the deploy window",
) -> IMEvent:
    return IMEvent(
        chat_id="chat-1",
        sender_id="user-1",
        sender_name="User",
        text=text,
        message_id="provider-message-1",
        chat_type=chat_type,
        mentions_agent=mentions_agent,
        reply_to_message_id=reply_to_message_id,
        source_account_identity=IMAccountPermissionIdentity(
            principal="addressing-fixture-bot", service="https://telegram.example.test"
        ),
        raw={},
    )


async def _ingest(runtime: StoredIngress, event: IMEvent) -> None:
    await CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    ).ingest_provider_event(_profile(), event)


def _posted(runtime: StoredIngress) -> PostedCommunicationMessage:
    assert len(runtime.submitted) == 1
    return PostCommunicationMessage.model_validate(runtime.submitted[0][1].data).message


async def test_a_group_message_addressed_to_nobody_is_recorded_without_waking(
    tmp_path: Path,
) -> None:
    """The Channel keeps the conversation; the Agent is not interrupted by it."""

    runtime = await _runtime(tmp_path)

    await _ingest(runtime, _event())

    assert _posted(runtime).addressing is MessageAddressing.AMBIENT
    await runtime.aclose()


async def test_a_group_mention_of_the_agent_wakes_it(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)

    await _ingest(runtime, _event(mentions_agent=True))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED
    await runtime.aclose()


async def test_a_group_reply_to_the_agents_own_message_wakes_it(tmp_path: Path) -> None:
    """Replying is how a human addresses an author; nobody mentions again."""

    runtime = await _runtime(tmp_path)
    parent = await agent_posts(runtime, _CONTEXT, _CHANNEL, "canonical-parent-1")
    await agent_sent(runtime, _CONTEXT, _ENDPOINT, "provider-parent-99", parent)

    await _ingest(
        runtime,
        _event(mentions_agent=False, reply_to_message_id="provider-parent-99"),
    )

    posted = _posted(runtime)
    assert posted.reply_to == parent
    assert posted.addressing is MessageAddressing.DIRECTED
    await runtime.aclose()


async def test_a_group_reply_to_a_third_party_does_not_wake_the_agent(
    tmp_path: Path,
) -> None:
    """No delivery of the Agent's own carries that receipt, so it addresses someone else."""

    runtime = await _runtime(tmp_path)
    parent = await agent_posts(runtime, _CONTEXT, _CHANNEL, "canonical-parent-1")
    await agent_sent(runtime, _CONTEXT, _ENDPOINT, "provider-parent-99", parent)

    await _ingest(
        runtime,
        _event(mentions_agent=False, reply_to_message_id="provider-parent-other"),
    )

    posted = _posted(runtime)
    assert posted.reply_to is None
    assert posted.addressing is MessageAddressing.AMBIENT
    await runtime.aclose()


async def test_a_direct_message_always_wakes_the_agent(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)

    await _ingest(runtime, _event(chat_type=IMChatType.DIRECT, mentions_agent=False))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED
    await runtime.aclose()


async def test_an_unclassifiable_chat_type_wakes_the_agent(
    tmp_path: Path,
) -> None:
    """Never withhold a message because the conversation could not be classified."""

    runtime = await _runtime(tmp_path)

    await _ingest(runtime, _event(chat_type=IMChatType.UNKNOWN, mentions_agent=False))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED
    await runtime.aclose()


async def test_an_undetermined_mention_wakes_the_agent(
    tmp_path: Path,
) -> None:
    """An adapter that could not resolve the Agent's own identity reports None."""

    runtime = await _runtime(tmp_path)

    await _ingest(runtime, _event(mentions_agent=None))

    assert _posted(runtime).addressing is MessageAddressing.DIRECTED
    await runtime.aclose()


async def test_unrouted_ingress_without_canonical_custody_is_explicitly_refused(
    tmp_path: Path,
) -> None:
    """This routing fixture cannot claim custody without canonical configuration."""

    runtime = await _runtime(tmp_path, routes=False)
    records: list[object] = []
    sink_id = logger.add(records.append)
    try:
        with pytest.raises(InboundEventRefused) as failure:
            await _ingest(runtime, _event(chat_type=IMChatType.DIRECT))
    finally:
        logger.remove(sink_id)

    assert runtime.submitted == []
    assert failure.value.kind is InboundEventRefusalKind.DISCOVERY_PRESERVATION
    unrouted = [str(record) for record in records if "no destination" in str(record)]
    assert unrouted == []
    await runtime.aclose()


async def test_the_person_a_setup_greeted_opens_the_chat_with_the_first_message(
    tmp_path: Path,
) -> None:
    """Exactly the greeted person binds the chat; anyone else is not let in."""

    runtime = await _runtime(tmp_path, routes=False)
    profile = _profile()
    identity = IMAccountPermissionIdentity(
        principal="addressing-fixture-bot", service="https://telegram.example.test"
    )
    activation = code_call("1", "im.activate_for_context", {}).model_copy(
        update={"context_id": _CONTEXT}
    )
    greeting = message_send(
        "greeting-1",
        context_id=_CONTEXT,
        endpoint_id=_ENDPOINT,
        target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider="telegram",
            chat_id=None,
            setup_person="user-1",
            profile_id=profile.profile_id,
            profile_owner=profile.owner,
            binding=prepared_im_delivery_binding(
                owner=profile.owner, platform="telegram", name="main", identity=identity
            ),
        ),
        activation=GreetedActivation(
            operation_id=activation.operation_id,
            profile_name="main",
            channel_id=_CHANNEL,
        ),
    )
    await runtime.contexts[_CONTEXT].store.step(lambda tx: tx.put(activation, greeting))
    direct = _event(chat_type=IMChatType.DIRECT, text="hello")

    with pytest.raises(InboundEventRefused):
        await _ingest(runtime, direct.model_copy(update={"sender_id": "user-2"}))
    assert runtime.submitted == []

    await _ingest(runtime, direct)

    *_binding, (_context_id, last) = runtime.submitted
    posted = PostCommunicationMessage.model_validate(last.data).message
    assert posted.sender_endpoint_id == _ENDPOINT
    held = await runtime.contexts[_CONTEXT].read(
        lambda rows: (
            is_member(rows, posted.channel_id, _ENDPOINT),
            is_member(rows, posted.channel_id, context_endpoint_id(_CONTEXT)),
            endpoint_row(rows, _ENDPOINT).endpoint.descriptor,
        )
    )
    assert held[:2] == (True, True)
    assert isinstance(held[2], ImEndpointDescriptor)
    assert held[2].setup_person == "user-1"
    await runtime.aclose()


async def test_a_refusal_leaves_a_record_naming_its_reason(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)
    records: list[object] = []
    sink_id = logger.add(records.append)
    try:
        await _ingest(runtime, _event(text="/start", mentions_agent=True))
    finally:
        logger.remove(sink_id)

    assert runtime.submitted == []
    refusals = [str(record) for record in records if "refused by policy" in str(record)]
    assert len(refusals) == 1
    assert "control_command" in refusals[0]
    await runtime.aclose()


@pytest.mark.parametrize(
    "event",
    (
        pytest.param(
            _event(mentions_agent=True).model_copy(update={"role": IMRole.AGENT}),
            id="self-authored",
        ),
        pytest.param(
            _event(text="/start", mentions_agent=True),
            id="control-command",
        ),
    ),
)
async def test_existence_refusals_are_unchanged(tmp_path: Path, event: IMEvent) -> None:
    """Self-authored and control-command traffic still becomes no Message at all."""

    runtime = await _runtime(tmp_path)

    await _ingest(runtime, event)

    assert runtime.submitted == []
    await runtime.aclose()


async def test_a_refused_control_command_reply_to_agent_message_records_source_failure(
    tmp_path: Path,
) -> None:
    """A refused /command replying to a delivered Agent message tells that Context."""

    runtime = await _runtime(tmp_path)
    parent = await agent_posts(runtime, _CONTEXT, _CHANNEL, "canonical-parent-1")
    await agent_sent(runtime, _CONTEXT, _ENDPOINT, "provider-parent-99", parent)
    try:
        await _ingest(
            runtime,
            _event(text="/ignore", reply_to_message_id="provider-parent-99"),
        )
        assert len(runtime.submitted) == 1
        context_id, command = runtime.submitted[0]
        assert context_id == _CONTEXT
        assert command.name == RECORD_SOURCE_FAILURE
        payload = RecordSourceFailure.model_validate(command.data)
        assert payload.owner_context_id == _CONTEXT
        assert payload.source.kind is SourceKind.IM
        assert payload.handling is SourceHandling.ITEM_REFUSED
        assert str(parent) in payload.item
    finally:
        await runtime.aclose()


async def test_an_unrelated_control_command_records_no_source_failure(
    tmp_path: Path,
) -> None:
    """A /command not replying to a delivered Agent message records nothing."""

    runtime = await _runtime(tmp_path)
    parent = await agent_posts(runtime, _CONTEXT, _CHANNEL, "canonical-parent-1")
    await agent_sent(runtime, _CONTEXT, _ENDPOINT, "provider-parent-99", parent)
    try:
        await _ingest(runtime, _event(text="/help"))
        assert runtime.submitted == []
    finally:
        await runtime.aclose()
