"""Normalized app routing and interaction contracts; custody is exercised by Host tests."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.message_sends import message_send
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport, card_values
from helpers.stored_ingress import (
    StoredIngress,
    agent_posts,
    agent_sent,
    open_ingress,
    routed,
)
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.plugin.endpoint import EndpointKind, im_session_endpoint_id
from perdura.abi.plugin.gateway import (
    IMEvent,
    InboundEventRefusalKind,
    InboundEventRefused,
    InboundMessageAttachment,
    RefusedInboundItem,
)
from perdura.abi.plugin.interaction import FormInteraction
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ChoiceOption,
    ChooseOneRequest,
    ChooseOneResponse,
    InteractionIntent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AuthorizationBlock,
    ContextPermissionObject,
    MessagingAccountPermissionObject,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.resource import MediaType
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_im_event,
)
from perdura.app.interaction_rendering import render_interaction_request
from perdura.app.source_supervision import SupervisedSource, tell_unavailable
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.interaction_commands import ResolveInteraction
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.events.source_failure import (
    RECORD_SOURCE_FAILURE,
    RecordSourceFailure,
    SourceHandling,
    SourceKind,
)
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    OPERATION,
    PERMISSION_RULE,
    ContextTransaction,
)
from perdura.kernel.context.security_commands import (
    CHANGE_CONTEXT_PERMISSIONS,
    ChangeContextPermissions,
)
from perdura.kernel.instance.gateways import (
    GatewayProfile,
    GatewayProfileId,
    RegisterGatewaySession,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.rows import row_key
from perdura.kernel.resource.context_rows import registered_resource
from perdura.plugins.builtin.telegram.adapter import (
    TelegramAdapter,
    parse_telegram_callback_query,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel

_CONTEXT = ContextId("context-1")
_CHANNEL = ChannelId("channel-1")
_CHOICE_CONTEXT = ContextId("context-choice")


def _profile() -> GatewayProfile:
    return GatewayProfile(
        profile_id=GatewayProfileId("telegram:main"),
        owner=IMProfileOwner.instance(),
        platform="telegram",
        connection_name="main",
    )


def _event() -> IMEvent:
    return IMEvent(
        chat_id="chat-1",
        sender_id="user-1",
        sender_name="User",
        title="Project Alpha",
        display_name="Alice Chen",
        text="hello",
        message_id="provider-message-1",
        raw={},
    )


def _chat(
    context_id: ContextId, profile: GatewayProfile, session: str = "chat-1"
) -> CommunicationEndpoint:
    """The provider conversation a Context talks in through this connection."""

    return CommunicationEndpoint(
        endpoint_id=im_session_endpoint_id(
            profile.platform, profile.connection_name, session
        ),
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=profile.platform,
            connection=profile.connection_name,
            session=session,
            name="Alice Chen",
            owner_context_id=context_id,
            profile_id=profile.profile_id,
            profile_owner=profile.owner,
        ),
    )


async def _runtime(
    tmp_path: Path,
    *memberships: tuple[ContextId, ChannelId],
    rows: tuple[BaseModel, ...] = (),
) -> StoredIngress:
    """Contexts that are each in the chat by one Channel; `rows` go to every one."""

    return await open_ingress(
        tmp_path,
        _profile(),
        {
            context_id: (
                *routed(context_id, channel_id, _chat(context_id, _profile())),
                *rows,
            )
            for context_id, channel_id in memberships
        },
    )


async def test_im_ingress_discovers_session_without_automatic_job_attachment(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path)

    await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )

    assert len(runtime.instance_commands) == 1
    assert runtime.submitted == []
    discovered = RegisterGatewaySession.model_validate(
        runtime.instance_commands[0].data
    ).session
    assert str(discovered.session_id) == "im:telegram:main:chat-1"
    assert discovered.title == "Project Alpha"
    assert discovered.display_name == "Alice Chen"
    await runtime.aclose()


async def test_im_ingress_posts_only_through_the_unique_existing_membership(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))

    await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )

    assert len(runtime.submitted) == 1
    context_id, command = runtime.submitted[0]
    assert context_id == _CONTEXT
    assert command.name == POST_MESSAGE
    posted = PostCommunicationMessage.model_validate(command.data).message
    assert posted.channel_id == _CHANNEL
    assert posted.sender_endpoint_id == im_session_endpoint_id(
        "telegram", "main", "chat-1"
    )
    await runtime.aclose()


@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (ContextOwnerFailure.RECORDS_INVALID, InboundEventRefused),
        (ContextOwnerFailure.STORE_FAILED, ContextRuntimeUnavailableError),
    ],
)
async def test_only_a_damaged_row_refuses_the_event_and_keeps_the_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: ContextOwnerFailure,
    raised: type[Exception],
) -> None:
    """A store that may read again still fails the profile, which redelivers."""

    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))

    async def submit(context_id: ContextId, *_command: object, **_kept: object) -> None:
        raise ContextRuntimeUnavailableError(
            context_id, cause=ContextUnavailableCause.OWNER_FAILED, failure=failure
        )

    monkeypatch.setattr(runtime, "submit", submit)
    with pytest.raises(raised):
        await CommunicationIngressService(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=None,
        ).ingest(
            normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
        )
    await runtime.aclose()


async def test_im_ingress_redelivery_is_one_message(
    tmp_path: Path,
) -> None:
    """A provider replay may re-enter the app, but commits nothing new."""

    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    service = CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    )

    await service.ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )
    await service.ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )

    assert [command.name for _context_id, command in runtime.submitted] == [
        POST_MESSAGE
    ]
    await runtime.aclose()


async def test_im_ingress_rejects_ambiguous_cross_context_membership(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(
        tmp_path,
        (_CONTEXT, _CHANNEL),
        (ContextId("context-2"), ChannelId("channel-2")),
    )

    result = await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(
        normalize_im_event(_profile(), _event(), occurred_at=runtime.command_time())
    )
    assert result.route_count == 2
    assert result.submitted_effect_count == 0
    assert runtime.submitted == []
    await runtime.aclose()


@pytest.mark.parametrize("action", ["ordinary", "review", "review_advanced", "unshown"])
async def test_an_answer_pressed_on_a_card_names_the_rules_it_showed(
    tmp_path: Path, action: str
) -> None:
    review_action = action in {"review", "review_advanced"}
    native_action = action != "ordinary"
    revision = 4 if action == "review_advanced" else 0
    target = ContextPermissionObject(instance_id=LOCAL_INSTANCE_ID, context_id=_CONTEXT)
    rule = ObjectPermissionRule(
        id="recorded-rule",
        object=target,
        owner_context_id=_CONTEXT,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    block = AuthorizationBlock(
        rule_id=rule.id,
        writer_context_id=_CONTEXT,
        writer_revision=0,
        object=target,
        level=PermissionLevel.NONE,
        lifetime=PermissionRuleLifetime.CONTINUING,
        broader=False,
        requesting_context_id=_CONTEXT,
    )
    request = ApprovalRequest(
        goal_epoch=INITIAL_PERMISSION_GOAL_EPOCH,
        intent=InteractionIntent.APPROVAL,
        title="Approve",
        blocks=(block,) if review_action else (),
        permissions=(
            PermissionRequest(
                requirements=(
                    PermissionRequirement(object=target, level=PermissionLevel.READ),
                ),
                reason="Inspect the participating Context",
            ),
        ),
    )
    runtime = await _runtime(
        tmp_path, (_CONTEXT, _CHANNEL), rows=(rule,) if review_action else ()
    )
    store = runtime.contexts[_CONTEXT].store
    await store.step(
        lambda tx: tx.put(tx.context.model_copy(update={"revision": revision}))
    )
    request_id = await agent_posts(
        runtime,
        _CONTEXT,
        _CHANNEL,
        "request-message-1",
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=None,
            request=request,
        ),
    )
    event = _event().model_copy(
        update={
            "text": "",
            "raw": {
                "interaction_kind": "interaction_response",
                "request_message_id": str(request_id),
                "response": {
                    "intent": "approval",
                    "decision": "always" if native_action else "approve",
                },
                **({"review_shown_rules": True} if native_action else {}),
            },
        }
    )
    arriving = CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    if action == "unshown":
        with pytest.raises(InboundEventRefused):
            await arriving
        assert runtime.submitted == []
        await runtime.aclose()
        return

    await arriving
    resolution = ResolveInteraction.model_validate(runtime.submitted[0][1].data)
    assert resolution.request_message_id == request_id
    assert resolution.response.intent is InteractionIntent.APPROVAL
    rules = await store.read(lambda rows: rows.all(PERMISSION_RULE))
    if review_action:
        [change] = resolution.response.rule_changes
        assert change.rule_id == rule.id
        assert change.writer_context_id == _CONTEXT
        assert change.expected_revision == revision
        assert change.level is PermissionLevel.READ
        assert change.lifetime is PermissionRuleLifetime.CONTINUING
        assert [held.level for held in rules] == [PermissionLevel.READ]
    await runtime.aclose()


async def test_a_reply_in_a_chat_names_the_message_the_agent_sent(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    parent = await agent_posts(runtime, _CONTEXT, _CHANNEL, "canonical-parent-1")
    endpoint_id = im_session_endpoint_id("telegram", "main", "chat-1")
    await agent_sent(runtime, _CONTEXT, endpoint_id, "provider-parent-99", parent)
    event = _event().model_copy(update={"reply_to_message_id": "provider-parent-99"})

    await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    posted = PostCommunicationMessage.model_validate(
        runtime.submitted[0][1].data
    ).message
    assert posted.reply_to == parent
    await runtime.aclose()


async def test_normalized_ingress_registers_media_before_message_commit(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    event = _event().model_copy(
        update={
            "text": "photo",
            "attachments": (
                InboundMessageAttachment(
                    name="photo.jpg",
                    content_type=MediaType("image/jpeg"),
                    content=b"image-bytes",
                ),
            ),
        }
    )

    await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    posted = PostCommunicationMessage.model_validate(
        runtime.submitted[0][1].data
    ).message
    (attached,) = posted.attachments
    held = await runtime.contexts[_CONTEXT].store.read(
        lambda rows: registered_resource(rows, attached.resource_id)
    )
    assert (held.media_type, held.size) == ("image/jpeg", len(b"image-bytes"))
    await runtime.aclose()


_AN_ANSWER = {"intent": "approval", "decision": "approve"}


@pytest.mark.parametrize(
    ("update", "kind"),
    [
        ({"message_id": ""}, InboundEventRefusalKind.NO_PROVIDER_KEY),
        ({"text": "  "}, InboundEventRefusalKind.NO_CONTENT),
        ({"text": "/start"}, InboundEventRefusalKind.INGRESS_POLICY),
        (
            {"raw": {"interaction_kind": "interaction_response", "response": "yes"}},
            InboundEventRefusalKind.MALFORMED_RESPONSE,
        ),
        (
            {
                "raw": {
                    "interaction_kind": "interaction_response",
                    "response": _AN_ANSWER,
                }
            },
            InboundEventRefusalKind.MALFORMED_RESPONSE,
        ),
        (
            {
                "raw": {
                    "interaction_kind": "interaction_response",
                    "request_message_id": "request-1",
                    "response": {"intent": "approval", "decision": "perhaps"},
                }
            },
            InboundEventRefusalKind.RESPONSE_CONTRACT,
        ),
    ],
)
def test_an_event_ingress_cannot_validate_is_refused_with_its_kind(
    update: dict[str, object], kind: InboundEventRefusalKind
) -> None:
    """IM-REFUSE-002: an inadmissible event is one exception type with a kind."""

    with pytest.raises(InboundEventRefused) as refused:
        normalize_im_event(
            _profile(), _event().model_copy(update=update), occurred_at=OccurredAt(1.0)
        )

    assert refused.value.kind is kind


async def test_a_response_that_names_no_request_of_the_job_is_refused(
    tmp_path: Path,
) -> None:
    """IM-TGCARD-004: a press on a card no delivery recorded commits nothing."""

    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    another = await agent_posts(runtime, _CONTEXT, _CHANNEL, "another-message")
    await agent_sent(
        runtime,
        _CONTEXT,
        im_session_endpoint_id("telegram", "main", "chat-1"),
        "4241",
        another,
    )
    press = _event().model_copy(
        update={
            "text": "",
            "reply_to_message_id": "4242",
            "raw": {"interaction_kind": "interaction_response", "response": _AN_ANSWER},
        }
    )

    with pytest.raises(InboundEventRefused) as refused:
        await CommunicationIngressService(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=None,
        ).ingest(
            normalize_im_event(_profile(), press, occurred_at=runtime.command_time())
        )

    assert refused.value.kind is InboundEventRefusalKind.UNKNOWN_REQUEST
    assert refused.value.request_reference == "4242"
    assert runtime.submitted == []
    await runtime.aclose()


# A canonical MessageId is a 64-character digest.
_CHOICE_REQUEST_ID = MessageId(sha256(b"a choice request").hexdigest())
_CHOICE_REQUEST = ChooseOneRequest(
    intent=InteractionIntent.CHOOSE_ONE,
    title="Drink",
    body="Choose a drink.",
    question="Which drink?",
    options=(
        ChoiceOption(value="tea", label="Tea"),
        ChoiceOption(value="coffee", label="Coffee"),
    ),
)


async def _context_asking_a_choice(
    tmp_path: Path, platform: str, chat_id: str
) -> tuple[StoredIngress, GatewayProfile]:
    """One Context that asked `_CHOICE_REQUEST` on a provider chat."""

    profile = GatewayProfile(
        profile_id=GatewayProfileId(f"{platform}:main"),
        owner=IMProfileOwner.context(_CHOICE_CONTEXT),
        platform=platform,
        connection_name="main",
    )
    chat = _chat(_CHOICE_CONTEXT, profile, chat_id)
    runtime = await open_ingress(
        tmp_path, profile, {_CHOICE_CONTEXT: routed(_CHOICE_CONTEXT, _CHANNEL, chat)}
    )
    await agent_posts(
        runtime,
        _CHOICE_CONTEXT,
        _CHANNEL,
        str(_CHOICE_REQUEST_ID),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CHOICE_CONTEXT,
            run_id=None,
            request=_CHOICE_REQUEST,
        ),
    )
    return runtime, profile


def _committed_choice_answer(runtime: StoredIngress) -> ChooseOneResponse:
    assert len(runtime.submitted) == 1
    posted = PostCommunicationMessage.model_validate(
        runtime.submitted[0][1].data
    ).message
    assert posted.reply_to == _CHOICE_REQUEST_ID
    assert isinstance(posted.content, InteractionResponseContent)
    response = posted.content.response
    assert isinstance(response, ChooseOneResponse)
    return response


async def test_text_typed_on_a_feishu_choice_card_reaches_the_run_as_its_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Card as built, action as the SDK hands it over, event as the adapter queued it."""

    runtime, profile = await _context_asking_a_choice(tmp_path, "feishu", "chat-1")
    interaction = render_interaction_request(_CHOICE_REQUEST)
    assert isinstance(interaction, FormInteraction)
    transport = ScriptedFeishuTransport(monkeypatch)
    adapter = builtin_plugin_module("feishu", "adapter").FeiShuAdapter(
        egress=host_configured_egress,
        app_id="app",
        app_secret="secret",  # pragma: allowlist secret
        connection_name="main",
    )
    await adapter.connect()
    try:
        await adapter.send_interaction("chat-1", str(_CHOICE_REQUEST_ID), interaction)
        values = card_values(transport.cards[-1])
        submit_value = next(
            value for value in values if value.get("action") == "form_response"
        )
        callback = asyncio.create_task(
            transport.click(submit_value, form_value={"custom_text": "Oat milk"})
        )
        event = await asyncio.wait_for(
            anext(adapter.events()), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        result = await CommunicationIngressService(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=None,
        ).ingest(normalize_im_event(profile, event, occurred_at=runtime.command_time()))
        await adapter.acknowledge(event)
        await callback
    finally:
        transport.close()
        await adapter.disconnect()

    assert result is not None and result.submitted_effect_count == 1
    answer = _committed_choice_answer(runtime)
    assert answer.selected_value is None
    assert answer.custom_text == "Oat milk"
    await runtime.aclose()


async def test_an_option_pressed_on_a_telegram_choice_reaches_the_run_as_its_answer(
    tmp_path: Path,
) -> None:
    """Card as the adapter sent it, press as it parses, request found by its delivery."""

    card_message_id = 900
    runtime, profile = await _context_asking_a_choice(tmp_path, "telegram", "777")
    await agent_sent(
        runtime,
        _CHOICE_CONTEXT,
        im_session_endpoint_id("telegram", "main", "777"),
        str(card_message_id),
        _CHOICE_REQUEST_ID,
    )
    payloads = []

    def respond(request):
        payloads.append(
            json.loads(request.content) if request.content else dict(request.url.params)
        )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "id": 1,
                    "is_bot": True,
                    "username": "fixture",
                    "message_id": card_message_id,
                },
            },
        )

    adapter = TelegramAdapter(
        egress=configured_transport_egress(httpx.MockTransport(respond)),
        token="test-token",
    )
    await adapter.connect()
    try:
        sent = await adapter.send_interaction(
            "777", str(_CHOICE_REQUEST_ID), render_interaction_request(_CHOICE_REQUEST)
        )
    finally:
        await adapter.disconnect()
    assert sent.message_ref.message_id == str(card_message_id)
    payload = next(payload for payload in payloads if "reply_markup" in payload)
    buttons = [
        button for row in payload["reply_markup"]["inline_keyboard"] for button in row
    ]
    assert [button["text"] for button in buttons] == ["Tea", "Coffee"]

    event = parse_telegram_callback_query(
        {
            "id": "callback-1",
            "data": buttons[0]["callback_data"],
            "from": {"id": 42, "first_name": "Alice"},
            "message": {"message_id": card_message_id, "chat": {"id": 777}},
        }
    )
    assert event is not None
    result = await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(normalize_im_event(profile, event, occurred_at=runtime.command_time()))

    assert result is not None and result.submitted_effect_count == 1
    answer = _committed_choice_answer(runtime)
    assert answer.selected_value == "tea"
    assert answer.custom_text == ""
    await runtime.aclose()


@pytest.mark.parametrize(
    ("asked_in", "receipt", "option", "refused"),
    [
        ("777", "900", 1, None),
        # The send of the card is not recorded yet.
        ("777", None, 1, None),
        ("777", "901", 1, InboundEventRefusalKind.UNKNOWN_REQUEST),
        ("888", "900", 1, InboundEventRefusalKind.UNKNOWN_REQUEST),
        ("888", None, 1, InboundEventRefusalKind.UNKNOWN_REQUEST),
        ("777", "900", 2, InboundEventRefusalKind.MALFORMED_RESPONSE),
    ],
)
async def test_the_id_in_a_button_gives_no_right(
    tmp_path: Path,
    asked_in: str,
    receipt: str | None,
    option: int,
    refused: InboundEventRefusalKind | None,
) -> None:
    """The card went to the chat of the press, as the message that was pressed."""

    runtime, profile = await _context_asking_a_choice(tmp_path, "telegram", "777")
    sent = message_send(
        _CHOICE_REQUEST_ID,
        context_id=_CHOICE_CONTEXT,
        endpoint_id=im_session_endpoint_id("telegram", "main", asked_in),
        receipt=receipt,
    )

    def replace_the_send(tx: ContextTransaction) -> None:
        """The posted request already has a send to its own chat."""

        for row in tx.where(OPERATION, "sends_message", row_key(_CHOICE_REQUEST_ID)):
            tx.delete(row)
        tx.put(sent)

    await runtime.contexts[_CHOICE_CONTEXT].store.step(replace_the_send)
    event = parse_telegram_callback_query(
        {
            "id": "callback-1",
            "data": f"option|{option}|{_CHOICE_REQUEST_ID}",
            "from": {"id": 42, "first_name": "Alice"},
            "message": {"message_id": 900, "chat": {"id": 777}},
        }
    )
    assert event is not None
    envelope = normalize_im_event(profile, event, occurred_at=runtime.command_time())
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    if refused is None:
        await service.ingest(envelope)
        assert _committed_choice_answer(runtime).selected_value == "coffee"
    else:
        with pytest.raises(InboundEventRefused) as error:
            await service.ingest(envelope)
        assert error.value.kind is refused
        assert runtime.submitted == []
    await runtime.aclose()


async def test_a_refused_attachment_is_stated_to_the_routed_context_beside_its_message(
    tmp_path: Path,
) -> None:
    approval_grants = HostApprovalGrants()
    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    event = _event().model_copy(
        update={
            "refused_items": (
                RefusedInboundItem(name="video.mp4", reason="over the limit"),
            )
        }
    )

    await CommunicationIngressService(
        runtime,
        approval_grants=approval_grants,
        always_allow=None,
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))
    # A redelivery of the same event states the refusal under the same identity.
    await CommunicationIngressService(
        runtime,
        approval_grants=approval_grants,
        always_allow=None,
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    names = [command.name for _context_id, command in runtime.submitted]
    assert names == [RECORD_SOURCE_FAILURE, POST_MESSAGE, RECORD_SOURCE_FAILURE]
    first, _post, again = runtime.submitted
    assert first[0] == _CONTEXT
    refused = RecordSourceFailure.model_validate(first[1].data)
    assert refused.handling is SourceHandling.ITEM_REFUSED
    assert refused.owner_context_id == _CONTEXT
    assert refused.source.kind is SourceKind.IM
    assert refused.item == "video.mp4"
    assert again[1].command_id == first[1].command_id
    await runtime.aclose()


async def test_an_event_whose_every_item_was_refused_still_reaches_its_context(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    event = _event().model_copy(
        update={
            "text": "",
            "refused_items": (
                RefusedInboundItem(name="video.mp4", reason="over the limit"),
            ),
        }
    )

    await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))

    assert [command.name for _context_id, command in runtime.submitted] == [
        RECORD_SOURCE_FAILURE
    ]
    await runtime.aclose()


async def test_a_dead_connection_is_stated_to_every_context_it_routes_to(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(
        tmp_path,
        (_CONTEXT, _CHANNEL),
        (ContextId("context-2"), ChannelId("channel-2")),
    )
    other = _profile().model_copy(update={"connection_name": "other"})
    service = CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    )

    routed = await service.source_contexts(_profile())
    assert set(routed) == {_CONTEXT, ContextId("context-2")}
    assert await service.source_contexts(other) == ()

    source = service.source(_profile())
    assert set(source.possible()) == set(routed)
    for _host in range(2):
        for context_id in routed:
            await tell_unavailable(
                source.runtime,
                context_id,
                source.identity,
                reason="provider websocket closed",
            )
    # Another connection that comes back ends nothing, and this one ends it once.
    for context_id in routed:
        await service.source(other).tell_restored(context_id)
        await source.tell_restored(context_id)
        await source.tell_restored(context_id)

    stated = [
        (context_id, RecordSourceFailure.model_validate(command.data))
        for context_id, command in runtime.submitted
    ]
    assert all(fact.owner_context_id == context_id for context_id, fact in stated)
    assert all(fact.source.kind is SourceKind.IM for _c, fact in stated)
    assert all(fact.source.name == "main" for _c, fact in stated)
    for context_id in routed:
        assert [fact.handling for told, fact in stated if told == context_id] == [
            SourceHandling.UNAVAILABLE,
            SourceHandling.RESTORED,
        ]
    await runtime.aclose()


async def test_a_damaged_notice_hides_no_other_outage_and_no_end(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    source = service.source(_profile())
    other = service.source(_profile().model_copy(update={"connection_name": "another"}))

    async def tell(of: SupervisedSource) -> None:
        await tell_unavailable(runtime, _CONTEXT, of.identity, reason="closed")

    def stated() -> list[tuple[str, SourceHandling]]:
        facts = [
            RecordSourceFailure.model_validate(command.data)
            for _context, command in runtime.submitted
        ]
        return [(fact.source.name, fact.handling) for fact in facts]

    await tell(other)
    await tell(source)
    with closing(sqlite3.connect(tmp_path / f"{_CONTEXT}.db")) as store, store:
        store.execute(
            "UPDATE message_log SET data_json = X'7B' WHERE seq = "
            "(SELECT max(seq) FROM message_log WHERE name = 'event.source_unavailable')"
        )

    # The damaged notice may be of this outage or not: it is told, and then ended.
    await tell(source)
    await tell(source)
    await source.tell_restored(_CONTEXT)
    await other.tell_restored(_CONTEXT)
    await source.tell_restored(_CONTEXT)
    assert stated() == [
        ("another", SourceHandling.UNAVAILABLE),
        ("main", SourceHandling.UNAVAILABLE),
        ("main", SourceHandling.UNAVAILABLE),
        ("main", SourceHandling.RESTORED),
        ("another", SourceHandling.RESTORED),
    ]
    await runtime.aclose()


async def test_a_context_that_cannot_be_read_keeps_no_other_from_being_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = ContextId("context-2")
    runtime = await _runtime(
        tmp_path, (_CONTEXT, _CHANNEL), (other, ChannelId("channel-2"))
    )
    read = runtime.read

    async def unreadable(
        context_id: ContextId, question: Callable[[ContextRows], object]
    ) -> object:
        if context_id == _CONTEXT:
            raise ContextRuntimeUnavailableError(context_id)
        return await read(context_id, question)

    monkeypatch.setattr(runtime, "read", unreadable)
    service = CommunicationIngressService(
        runtime, approval_grants=HostApprovalGrants(), always_allow=None
    )
    assert await service.source_contexts(_profile()) == (other,)
    await runtime.aclose()


async def test_a_context_scoped_connection_states_its_owner_before_any_message(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, (_CONTEXT, ChannelId("c")))
    service = CommunicationIngressService(
        runtime,
        owner_context_id=_CONTEXT,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    )

    assert await service.source_contexts(
        _profile().model_copy(update={"connection_name": "unrouted"})
    ) == (_CONTEXT,)
    await runtime.aclose()


async def test_live_ingress_without_authenticated_account_is_explicitly_refused(
    tmp_path: Path,
) -> None:
    runtime = await _runtime(tmp_path, (_CONTEXT, _CHANNEL))
    with pytest.raises(InboundEventRefused) as failure:
        await CommunicationIngressService(
            runtime,
            approval_grants=HostApprovalGrants(),
            always_allow=None,
        ).ingest_provider_event(_profile(), _event())
    assert failure.value.kind is InboundEventRefusalKind.DISCOVERY_PRESERVATION
    assert runtime.submitted == []
    await runtime.aclose()


_ANCESTOR_A = ContextId("ancestor-a")
_ANCESTOR_B = ContextId("ancestor-b")
_BLOCK_RULE_ID = "blocking-rule"


def _ancestor_account(writer: ContextId) -> MessagingAccountPermissionObject:
    return MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(writer),
        platform="example",
        profile_name="main",
        account_identity="acct",
        service_identity="https://example.test",
    )


def _ancestor_rule(
    writer: ContextId, level: PermissionLevel = PermissionLevel.NONE
) -> ObjectPermissionRule:
    return ObjectPermissionRule(
        id=_BLOCK_RULE_ID,
        object=_ancestor_account(writer),
        owner_context_id=writer,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


async def _ancestor_world(
    tmp_path: Path,
    *writers: ContextId,
    held_level: PermissionLevel = PermissionLevel.NONE,
    chat_owner: ContextId = _CONTEXT,
    fail_on_permission: int | None = None,
) -> tuple[StoredIngress, MessageId]:
    class _FailingIngress(StoredIngress):
        def __init__(self, state, contexts):
            super().__init__(state, contexts)
            self._permission_attempts = 0

        async def submit(self, context_id, command, *, deadline):
            if command.name == CHANGE_CONTEXT_PERMISSIONS:
                self._permission_attempts += 1
                if (
                    fail_on_permission is not None
                    and self._permission_attempts == fail_on_permission
                ):
                    raise RuntimeError("interrupted")
            return await super().submit(context_id, command, deadline=deadline)

    members = (
        (_chat(_CONTEXT, _profile()),)
        if chat_owner == _CONTEXT
        else (
            _chat(_CONTEXT, _profile(), session="owner-chat"),
            _chat(chat_owner, _profile(), session="chat-1"),
        )
    )
    contexts = {
        _CONTEXT: routed(_CONTEXT, _CHANNEL, *members),
        **{writer: (_ancestor_rule(writer, held_level),) for writer in writers},
    }
    runtime = await open_ingress(
        tmp_path, _profile(), contexts, runtime=_FailingIngress
    )
    request = ApprovalRequest(
        goal_epoch=INITIAL_PERMISSION_GOAL_EPOCH,
        intent=InteractionIntent.APPROVAL,
        title="Allow the account",
        blocks=tuple(
            AuthorizationBlock(
                rule_id=_BLOCK_RULE_ID,
                writer_context_id=writer,
                writer_revision=0,
                object=_ancestor_account(writer),
                level=held_level,
                lifetime=PermissionRuleLifetime.CONTINUING,
                broader=True,
                requesting_context_id=_CONTEXT,
            )
            for writer in writers
        ),
        permissions=(
            PermissionRequest(
                requirements=tuple(
                    PermissionRequirement(
                        object=_ancestor_account(writer), level=PermissionLevel.READ
                    )
                    for writer in writers
                ),
                reason="Read the named account",
            ),
        ),
    )
    request_id = await agent_posts(
        runtime,
        _CONTEXT,
        _CHANNEL,
        "ancestor-card-1",
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=None,
            request=request,
        ),
    )
    return runtime, request_id


async def _ingest_ancestor_review(
    runtime: StoredIngress, request_id: MessageId, message_key: str
) -> None:
    event = _event().model_copy(
        update={
            "message_id": message_key,
            "text": "",
            "raw": {
                "interaction_kind": "interaction_response",
                "request_message_id": str(request_id),
                "response": {"intent": "approval", "decision": "always"},
                "review_shown_rules": True,
            },
        }
    )
    await CommunicationIngressService(
        runtime,
        approval_grants=HostApprovalGrants(),
        always_allow=None,
    ).ingest(normalize_im_event(_profile(), event, occurred_at=runtime.command_time()))


async def _ancestor_state(
    runtime: StoredIngress, writer: ContextId
) -> tuple[int, PermissionLevel]:
    def question(rows: ContextRows) -> tuple[int, PermissionLevel]:
        (rule,) = rows.all(PERMISSION_RULE)
        return rows.context.revision, rule.level

    return await runtime.contexts[writer].store.read(question)


def _ancestor_edits(runtime: StoredIngress) -> list[tuple[ContextId, int]]:
    return [
        (
            context_id,
            ChangeContextPermissions.model_validate(command.data).expected_revision,
        )
        for context_id, command in runtime.submitted
        if command.name == CHANGE_CONTEXT_PERMISSIONS
    ]


async def test_gateway_owner_writes_ancestor_once_and_exact_retry_does_not(
    tmp_path: Path,
) -> None:
    runtime, request_id = await _ancestor_world(tmp_path, _ANCESTOR_A)
    try:
        await _ingest_ancestor_review(runtime, request_id, "gateway-owner")
        assert await _ancestor_state(runtime, _ANCESTOR_A) == (1, PermissionLevel.READ)
        await _ingest_ancestor_review(runtime, request_id, "gateway-owner")
        assert _ancestor_edits(runtime) == [(_ANCESTOR_A, 0)]
        assert await _ancestor_state(runtime, _ANCESTOR_A) == (1, PermissionLevel.READ)
    finally:
        await runtime.aclose()


async def test_gateway_nonowner_writes_nothing_to_ancestor(tmp_path: Path) -> None:
    runtime, request_id = await _ancestor_world(
        tmp_path, _ANCESTOR_A, chat_owner=ContextId("someone-else")
    )
    try:
        with pytest.raises(InboundEventRefused, match="owner"):
            await _ingest_ancestor_review(runtime, request_id, "gateway-nonowner")
        assert runtime.submitted == []
        assert await _ancestor_state(runtime, _ANCESTOR_A) == (0, PermissionLevel.NONE)
    finally:
        await runtime.aclose()


async def test_gateway_different_request_same_rule_still_writes_ancestor(
    tmp_path: Path,
) -> None:
    runtime, request_id = await _ancestor_world(
        tmp_path, _ANCESTOR_A, held_level=PermissionLevel.READ
    )
    try:
        await _ingest_ancestor_review(runtime, request_id, "gateway-other-request")
        assert _ancestor_edits(runtime) == [(_ANCESTOR_A, 0)]
        assert await _ancestor_state(runtime, _ANCESTOR_A) == (1, PermissionLevel.READ)
    finally:
        await runtime.aclose()


async def test_gateway_partial_retry_finishes_remaining_ancestor_once(
    tmp_path: Path,
) -> None:
    runtime, request_id = await _ancestor_world(
        tmp_path, _ANCESTOR_A, _ANCESTOR_B, fail_on_permission=2
    )
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            await _ingest_ancestor_review(runtime, request_id, "gateway-partial")
        assert _ancestor_edits(runtime) == [(_ANCESTOR_A, 0)]
        assert await _ancestor_state(runtime, _ANCESTOR_B) == (0, PermissionLevel.NONE)

        for _ in range(2):
            await _ingest_ancestor_review(runtime, request_id, "gateway-partial")
        assert _ancestor_edits(runtime) == [(_ANCESTOR_A, 0), (_ANCESTOR_B, 0)]
        assert await _ancestor_state(runtime, _ANCESTOR_A) == (1, PermissionLevel.READ)
        assert await _ancestor_state(runtime, _ANCESTOR_B) == (1, PermissionLevel.READ)
    finally:
        await runtime.aclose()
