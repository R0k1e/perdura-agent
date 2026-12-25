"""What the Feishu adapter reads out of one inbound message event.

Feishu never puts a mention's identity in the text. The text carries an opaque
`@_user_1` placeholder and a parallel `mentions` array carries who it names, so
a pattern over the text can only answer "somebody was mentioned" — which is a
different question from "was I".

These build the real `P2ImMessageReceiveV1` from the raw event body the SDK
receives, so the field names under test are the provider's own.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.plugin.gateway import IMChatType, IMEvent
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu.adapter import (
    FeiShuAdapter,
)
from perdura.plugins.builtin.feishu.sdk_import import attr as _feishu_attr
from perdura.plugins.builtin.feishu.sdk_import import package as _feishu_package
from perdura.plugins.gateway.common.attachments import (
    MAX_INGRESS_BYTES,
    IngressMediaLimitExceeded,
)

lark = _feishu_package()
P2ImMessageReceiveV1 = _feishu_attr("api.im.v1.P2ImMessageReceiveV1")

_AGENT_OPEN_ID = "ou_agent_bot"
_HUMAN_OPEN_ID = "ou_someone_else"


class _SuccessfulResponse:
    def __init__(self, data: object) -> None:
        self.data = data

    def success(self) -> bool:
        return True


class _ChatResource:
    def get(self, _request: object) -> _SuccessfulResponse:
        return _SuccessfulResponse(SimpleNamespace(name="Project Alpha"))


class _UserResource:
    def get(self, _request: object) -> _SuccessfulResponse:
        return _SuccessfulResponse(
            SimpleNamespace(user=SimpleNamespace(name="Alice Chen"))
        )


class _FakeFeishuClient:
    im = SimpleNamespace(v1=SimpleNamespace(chat=_ChatResource()))
    contact = SimpleNamespace(v3=SimpleNamespace(user=_UserResource()))


def _event(
    *,
    message_id: str,
    chat_type: str = "group",
    text: str = "@_user_1 can you deploy",
    mentions: list[dict[str, object]] | None = None,
    parent_id: str = "",
) -> P2ImMessageReceiveV1:
    message: dict[str, object] = {
        "message_id": message_id,
        "chat_id": "oc_chat",
        "chat_type": chat_type,
        "message_type": "text",
        "create_time": "1700000000000",
        "content": json.dumps({"text": text}),
        "mentions": mentions or [],
    }
    if parent_id:
        message["parent_id"] = parent_id
    return P2ImMessageReceiveV1(
        {
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_sender", "user_id": "u_1"}},
                "message": message,
            },
        }
    )


def _media_event(
    *,
    message_id: str,
    chat_type: str = "group",
    message_type: str = "image",
) -> P2ImMessageReceiveV1:
    content: dict[str, object] = (
        {"image_key": "img_key_1"}
        if message_type == "image"
        else {"file_key": "file_key_1", "file_name": "report.pdf"}
    )
    return P2ImMessageReceiveV1(
        {
            "schema": "2.0",
            "header": {"event_type": "im.message.receive_v1"},
            "event": {
                "sender": {"sender_id": {"open_id": "ou_sender", "user_id": "u_1"}},
                "message": {
                    "message_id": message_id,
                    "chat_id": "oc_chat",
                    "chat_type": chat_type,
                    "message_type": message_type,
                    "create_time": "1700000000000",
                    "content": json.dumps(content),
                },
            },
        }
    )


class _SDKDispatchFailed(RuntimeError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__()


async def receive_feishu_event(
    data: P2ImMessageReceiveV1,
    *,
    agent_identity: str = "",
    failure: Exception | None = None,
    resource_requests: list[httpx.Request] | None = None,
) -> IMEvent:
    with pytest.MonkeyPatch.context() as patch:
        transport = ScriptedFeishuTransport(patch)
        statuses: list[int] = []
        dispatch = lark.EventDispatcherHandler.do

        def record_dispatch(handler, request):
            response = dispatch(handler, request)
            statuses.append(response.status_code)
            return response

        patch.setattr(lark.EventDispatcherHandler, "do", record_dispatch)
        patch.setattr(
            "perdura.plugins.builtin.feishu.adapter.fetch_bot_identity",
            transport.bot_identity,
        )
        patch.setattr(
            "perdura.plugins.builtin.feishu.adapter.load_websocket_client_module",
            lambda: transport.module,
        )

        async def bot_identity(config):
            return (
                SimpleNamespace(open_id=agent_identity, name="Perdura")
                if agent_identity
                else None
            )

        def identity(request):
            return _SuccessfulResponse(
                SimpleNamespace(
                    name="Project Alpha", user=SimpleNamespace(name="Alice Chen")
                )
            )

        def authorize(config, request, option):
            option.tenant_access_token = "fixture-token"

        def resource(request: httpx.Request) -> httpx.Response:
            if resource_requests is not None:
                resource_requests.append(request)
            if isinstance(failure, httpx.HTTPStatusError):
                return httpx.Response(failure.response.status_code)
            if failure is not None:
                return httpx.Response(
                    200, headers={"content-length": str(MAX_INGRESS_BYTES + 1)}
                )
            return httpx.Response(
                200, content=b"binary-payload", headers={"content-type": "image/png"}
            )

        transport.bot_identity = bot_identity
        patch.setattr(
            "perdura.plugins.builtin.feishu.adapter.fetch_bot_identity", bot_identity
        )
        transport.identity = identity
        patch.setattr("perdura.plugins.builtin.feishu.adapter.verify", authorize)
        patch.setattr(
            "perdura.plugins.builtin.feishu.adapter.host_configured_client",
            lambda *args, **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(resource)
            ),
        )
        adapter = FeiShuAdapter(
            egress=host_configured_egress,
            app_id="app",
            app_secret="secret",  # pragma: allowlist secret - isolated transport fixture
        )
        await adapter.connect()
        stream = adapter.events()

        async def consume():
            event = await anext(stream)
            await adapter.acknowledge(event)
            return event

        observation = asyncio.create_task(consume())
        try:
            transport.acknowledged.clear()
            transport.incoming.put(lark.JSON.marshal(data).encode())
            await asyncio.wait_for(
                transport.acknowledged.wait(),
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            if transport.errors:
                # The stream hands over the failure and no event.
                with pytest.raises(httpx.HTTPStatusError):
                    await asyncio.wait_for(
                        observation, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                raise _SDKDispatchFailed(statuses[-1])
            return await asyncio.wait_for(
                observation, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
        finally:
            observation.cancel()
            await asyncio.gather(observation, return_exceptions=True)
            await stream.aclose()
            transport.close()
            await adapter.disconnect()


def _mention(key: str, open_id: str, name: str) -> dict[str, object]:
    return {
        "key": key,
        "id": {"open_id": open_id, "user_id": ""},
        "name": name,
        "mentioned_type": "user",
    }


@pytest.mark.parametrize(
    ("chat_type", "expected"),
    (
        ("group", IMChatType.GROUP),
        ("p2p", IMChatType.DIRECT),
        ("", IMChatType.UNKNOWN),
    ),
)
@pytest.mark.anyio
async def test_the_chat_kind_comes_from_the_provider(
    chat_type: str, expected: IMChatType
) -> None:
    event = await receive_feishu_event(
        _event(message_id=f"om_kind_{chat_type or 'absent'}", chat_type=chat_type)
    )

    assert event is not None
    assert event.chat_type is expected


@pytest.mark.anyio
async def test_a_mention_of_this_bot_is_reported() -> None:
    event = await receive_feishu_event(
        _event(
            message_id="om_mentions_agent",
            mentions=[_mention("@_user_1", _AGENT_OPEN_ID, "Perdura")],
        ),
        agent_identity=_AGENT_OPEN_ID,
    )

    assert event is not None
    assert event.mentions_agent is True


@pytest.mark.anyio
async def test_a_mention_of_somebody_else_is_not_reported_as_mine() -> None:
    """The text is identical in both cases; only the array tells them apart."""

    event = await receive_feishu_event(
        _event(
            message_id="om_mentions_other",
            mentions=[_mention("@_user_1", _HUMAN_OPEN_ID, "Alice")],
        ),
        agent_identity=_AGENT_OPEN_ID,
    )

    assert event is not None
    assert event.mentions_agent is False


@pytest.mark.anyio
async def test_without_its_own_identity_the_adapter_cannot_tell() -> None:
    event = await receive_feishu_event(
        _event(
            message_id="om_no_identity",
            mentions=[_mention("@_user_1", _AGENT_OPEN_ID, "Perdura")],
        )
    )

    assert event is not None
    assert event.mentions_agent is None


@pytest.mark.anyio
async def test_placeholders_are_replaced_by_the_names_they_stand_for() -> None:
    """An Agent reading `@_user_1` learns nothing the array does not already hold."""

    event = await receive_feishu_event(
        _event(
            message_id="om_readable",
            text="@_user_1 please ask @_user_2 first",
            mentions=[
                _mention("@_user_1", _AGENT_OPEN_ID, "Perdura"),
                _mention("@_user_2", _HUMAN_OPEN_ID, "Alice"),
            ],
        ),
        agent_identity=_AGENT_OPEN_ID,
    )

    assert event is not None
    assert event.text == "@Perdura please ask @Alice first"


@pytest.mark.anyio
async def test_a_nameless_mention_keeps_its_placeholder() -> None:
    """Losing the placeholder would lose the fact that somebody was addressed."""

    event = await receive_feishu_event(
        _event(
            message_id="om_nameless",
            mentions=[_mention("@_user_1", _AGENT_OPEN_ID, "")],
        ),
        agent_identity=_AGENT_OPEN_ID,
    )

    assert event is not None
    assert event.text == "@_user_1 can you deploy"
    assert event.mentions_agent is True


@pytest.mark.anyio
async def test_group_identity_enrichment_uses_provider_chat_title() -> None:
    event = await receive_feishu_event(_event(message_id="group-title", text="hello"))
    assert event.title == "Project Alpha"
    assert event.display_name == ""
    assert event.sender_name == "Alice Chen"


@pytest.mark.anyio
async def test_direct_identity_enrichment_uses_provider_user_name() -> None:
    event = await receive_feishu_event(
        _event(message_id="direct-name", chat_type="p2p", text="hello")
    )
    assert event.display_name == "Alice Chen"
    assert event.sender_name == "Alice Chen"


@pytest.mark.anyio
async def test_group_media_message_channel_name_matches_the_group_title() -> None:
    event = await receive_feishu_event(_media_event(message_id="om_media_group"))
    assert event.title == "Project Alpha"


@pytest.mark.anyio
async def test_direct_media_message_channel_name_uses_the_sender_display_name() -> None:
    event = await receive_feishu_event(
        _media_event(message_id="om_media_direct", chat_type="p2p", message_type="file")
    )
    assert event.display_name == "Alice Chen"
    assert event.sender_name == "Alice Chen"


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://open.feishu.example/resource")
    return httpx.HTTPStatusError(
        "refused", request=request, response=httpx.Response(status, request=request)
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    [
        IngressMediaLimitExceeded("Ingress response byte limit exceeded"),
        _status_error(403),
    ],
)
async def test_a_refused_media_resource_still_delivers_its_message(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """A resource over the limit, or one Feishu will not serve, is refused alone.

    The message is enqueued naming the refused file, so the websocket callback
    completes instead of failing the connection.
    """

    event = await receive_feishu_event(
        _media_event(message_id="om_media_refused", message_type="file"),
        failure=failure,
    )
    assert event.message_id == "om_media_refused"
    assert event.attachments == ()
    assert [item.name for item in event.refused_items] == ["report.pdf"]


@pytest.mark.anyio
async def test_a_transient_media_failure_is_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider server error fails the callback, so Feishu delivers it again."""

    with pytest.raises(_SDKDispatchFailed) as captured:
        await receive_feishu_event(
            _media_event(message_id="om_media_transient", message_type="file"),
            failure=_status_error(503),
        )
    assert captured.value.status_code == 500


@pytest.mark.anyio
async def test_reply_parent_id_is_recorded_as_reply_to_message_id() -> None:
    """A Feishu reply preserves parent_id as reply_to_message_id on IMEvent."""

    event = await receive_feishu_event(
        _event(
            message_id="om_reply_1",
            chat_type="p2p",
            text="/yes",
            parent_id="om_parent_42",
        )
    )
    assert event.reply_to_message_id == "om_parent_42"
