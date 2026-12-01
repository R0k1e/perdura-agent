"""Telegram public transport acceptance and lossless outbound text contracts."""

from __future__ import annotations

import json
import socket
import ssl

import anyio
import httpx
import pytest
from helpers.network_egress import configured_transport_egress
from perdura.abi.plugin.delivery import (
    DeliveryErrorCategory,
    ProviderDeliveryError,
    ProviderDeliveryPartialError,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    GatewayProfileId,
    IMSendRequest,
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.gateway_profile_generation import GatewayProfileRuntimeStatus
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.resource import MediaType
from perdura.infra.runtime.gateway.im_adapter_coordinator import IMAdapterRuntime
from perdura.plugins.builtin.telegram.adapter import TelegramAdapter
from perdura.plugins.gateway.common.attachments import MAX_INGRESS_BYTES
from perdura.primitive.identities import ResourceId

pytestmark = pytest.mark.contract_family("runtime.gateway")


def _update(update_id: int, *, media: bool = False) -> dict[str, object]:
    message: dict[str, object] = {
        "message_id": 10,
        "chat": {"id": 100, "type": "private"},
        "from": {"id": 9, "first_name": "User"},
    }
    if media:
        message["document"] = {"file_id": "file-1", "file_name": "report.txt"}
    else:
        message["text"] = "following text"
    return {"update_id": update_id, "message": message}


@pytest.mark.anyio
async def test_unaccepted_telegram_event_remains_available_at_the_provider_offset() -> (
    None
):
    offsets: list[int] = []

    def provider(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", maxsplit=1)[-1]
        if method == "getMe":
            result: object = {"id": 1, "username": "bot"}
        else:
            offsets.append(int(request.url.params["offset"]))
            result = [_update(11)]
        return httpx.Response(200, json={"ok": True, "result": result})

    adapter = TelegramAdapter(
        token="test-token",
        egress=configured_transport_egress(httpx.MockTransport(provider)),
    )
    async with adapter:
        first_stream = adapter.events()
        first = await anext(first_stream)
        await first_stream.aclose()
        replay_stream = adapter.events()
        replay = await anext(replay_stream)
        await replay_stream.aclose()
    assert replay.provider_key == first.provider_key
    assert offsets == [0, 0]


@pytest.mark.anyio
async def test_telegram_attachment_failure_retries_before_acknowledging_later_updates() -> (
    None
):
    file_attempts = 0
    offsets: list[int] = []

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal file_attempts
        method = request.url.path.rsplit("/", maxsplit=1)[-1]
        if request.url.path.startswith("/file/"):
            return httpx.Response(200, content=b"complete report")
        if method == "getMe":
            result: object = {"id": 1, "username": "bot"}
        elif method == "getFile":
            file_attempts += 1
            if file_attempts == 1:
                raise httpx.ConnectError("temporary attachment outage", request=request)
            result = {"file_path": "documents/report.txt"}
        else:
            offset = int(request.url.params["offset"])
            offsets.append(offset)
            result = (
                [_update(11, media=True), _update(12)]
                if offset <= 11
                else [_update(12)]
            )
        return httpx.Response(200, json={"ok": True, "result": result})

    adapter = TelegramAdapter(
        token="test-token",
        egress=configured_transport_egress(httpx.MockTransport(provider)),
    )
    async with adapter:
        stream = adapter.events()
        event = await anext(stream)
        await stream.aclose()
    assert tuple(item.content for item in event.attachments) == (b"complete report",)
    assert all(offset <= 11 for offset in offsets)


@pytest.mark.anyio
async def test_telegram_attachment_text_is_lossless_within_provider_caption_budget() -> (
    None
):
    texts: list[str] = []
    captions: list[str] = []

    def provider(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", maxsplit=1)[-1]
        if method == "sendMessage":
            texts.append(json.loads(request.content)["text"])
        elif method == "sendDocument":
            body = request.content.decode()
            marker = 'name="caption"\r\n\r\n'
            if marker in body:
                captions.append(body.split(marker, 1)[1].split("\r\n--", 1)[0])
        return httpx.Response(
            200, json={"ok": True, "result": {"id": 1, "message_id": 9}}
        )

    adapter = TelegramAdapter(
        token="test-token",
        egress=configured_transport_egress(httpx.MockTransport(provider)),
    )
    text = "a" * 1500
    async with adapter:
        await adapter.send(
            IMSendRequest(
                chat_id="100",
                text=text,
                attachments=(
                    ResolvedMessageAttachment(
                        resource_id=ResourceId("report"),
                        name="report.txt",
                        content_type=MediaType("text/plain"),
                        content=b"report",
                    ),
                ),
            )
        )
    assert all(len(item) <= 1024 for item in captions)
    assert all(len(item) <= 4096 for item in texts)
    assert "".join((*texts, *captions)) == text


@pytest.mark.anyio
@pytest.mark.parametrize("refusal", ("over_ingress_limit", "get_file_rejected"))
async def test_telegram_refused_media_is_skipped_and_the_next_update_arrives(
    refusal: str,
) -> None:
    """A file over the ingress limit, or one getFile rejects, is refused alone.

    Its update arrives naming the refused file, the offset advances past it,
    and the following update is delivered; the oversized body is never read.
    """

    offsets: list[int] = []
    bodies_read = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal bodies_read
        method = request.url.path.rsplit("/", maxsplit=1)[-1]
        if request.url.path.startswith("/file/"):
            bodies_read += 1
            return httpx.Response(
                200, headers={"Content-Length": str(MAX_INGRESS_BYTES + 1)}
            )
        if method == "getFile" and refusal == "get_file_rejected":
            return httpx.Response(
                400,
                json={
                    "ok": False,
                    "error_code": 400,
                    "description": "Bad Request: file is too big",
                },
            )
        if method == "getMe":
            result: object = {"id": 1}
        elif method == "getFile":
            result = {"file_path": "report.txt"}
        else:
            offset = int(request.url.params["offset"])
            offsets.append(offset)
            result = [
                update
                for update in (_update(11, media=True), _update(12))
                if int(update["update_id"]) >= offset
            ]
        return httpx.Response(200, json={"ok": True, "result": result})

    adapter = TelegramAdapter(
        token="test-token",
        egress=configured_transport_egress(httpx.MockTransport(provider)),
    )
    async with adapter:
        stream = adapter.events()
        refused = await anext(stream)
        await adapter.acknowledge(refused)
        following = await anext(stream)
        await adapter.acknowledge(following)
        await stream.aclose()
    assert refused.attachments == ()
    assert [item.name for item in refused.refused_items] == ["report.txt"]
    assert following.text == "following text"
    assert bodies_read == int(refusal == "over_ingress_limit")
    assert offsets[0] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("partial", (False, True))
async def test_telegram_rate_limit_preserves_retry_delay_and_partial_send_certainty(
    partial: bool,
) -> None:
    sends = 0

    def provider(request: httpx.Request) -> httpx.Response:
        nonlocal sends
        if request.url.path.endswith("getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})
        sends += 1
        if partial and sends == 1:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 9}})
        return httpx.Response(
            429,
            json={
                "ok": False,
                "error_code": 429,
                "description": "rate limited",
                "parameters": {"retry_after": 7},
            },
        )

    adapter = TelegramAdapter(
        token="test-token",
        egress=configured_transport_egress(httpx.MockTransport(provider)),
    )
    async with adapter:
        if partial:
            with pytest.raises(ProviderDeliveryPartialError) as partial_error:
                await adapter.send(IMSendRequest(chat_id="100", text="a" * 5000))
            provider_error = partial_error.value.cause
            assert isinstance(provider_error, ProviderDeliveryError)
        else:
            with pytest.raises(ProviderDeliveryError) as error:
                await adapter.send(IMSendRequest(chat_id="100", text="hello"))
            provider_error = error.value
    assert provider_error.failure.category is DeliveryErrorCategory.RATE_LIMITED
    assert provider_error.failure.retry_after_seconds == 7
    assert provider_error.failure.possibly_delivered is False
    assert sends == (2 if partial else 1)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    (
        "connect",
        "wrapped_network",
        "server_non_json",
        "rate_limit_non_json",
        "dns",
        "reset",
        "timeout",
        "server",
        "rate_limit",
        "auth",
        "config",
        "certificate",
    ),
)
@pytest.mark.parametrize("recovers", (True, False))
async def test_initial_connection_retries_only_transient_provider_failures(
    failure: str,
    recovers: bool,
) -> None:
    attempts = 0
    immediate = failure in {"auth", "config", "certificate"}
    polling = anyio.Event()

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if not request.url.path.endswith("getMe"):
            await polling.wait()
            return httpx.Response(200, json={"ok": True, "result": []})
        attempts += 1
        if recovers and attempts > 1:
            return httpx.Response(200, json={"ok": True, "result": {"id": 1}})
        if failure == "connect":
            raise httpx.ConnectError("temporary connection failure", request=request)
        if failure == "wrapped_network":
            raise httpx.ConnectError(
                "network unavailable", request=request
            ) from OSError("transport failed")
        if failure == "rate_limit_non_json":
            return httpx.Response(429, text="rate limited")
        if failure == "server_non_json":
            return httpx.Response(502, text="upstream unavailable")
        if failure == "dns":
            raise socket.gaierror(socket.EAI_AGAIN, "temporary DNS failure")
        if failure == "reset":
            raise ConnectionResetError("connection reset")
        if failure == "certificate":
            raise httpx.ConnectError(
                "certificate refused", request=request
            ) from ssl.SSLCertVerificationError("untrusted")
        if failure == "timeout":
            raise httpx.ReadTimeout("temporary timeout", request=request)
        status = {"server": 503, "rate_limit": 429, "auth": 401, "config": 400}[failure]
        return httpx.Response(
            status, json={"ok": False, "error_code": status, "description": "refused"}
        )

    class Builder:
        def build(self, profile: GatewayProfile) -> TelegramAdapter:
            return TelegramAdapter(
                token="test-token",
                egress=configured_transport_egress(httpx.MockTransport(provider)),
            )

    class Ingress:
        async def ingest_provider_event(self, profile, event):
            return None

    class Reporter:
        def __init__(self):
            self.failures = []
            self.ready_generations = []

        async def report(self, failure):
            self.failures.append(failure)

        async def ready(self, ready):
            self.ready_generations.append(ready)

        async def stopped(self, stopped):
            return None

    reporter = Reporter()
    profile = GatewayProfile(
        profile_id=GatewayProfileId("telegram:retry"),
        owner=IMProfileOwner.instance(),
        platform="telegram",
        connection_name="retry",
    )
    async with IMAdapterRuntime(
        builder=Builder(), ingress=Ingress(), failure_reporter=reporter
    ) as runtime:
        if recovers and not immediate:
            await runtime.connect(profile)
            assert (
                runtime.profile_status(profile.profile_id)
                is GatewayProfileRuntimeStatus.READY
            )
            assert attempts == 2
            assert len(reporter.ready_generations) == 1
            assert reporter.failures == []
        else:
            with pytest.raises((httpx.HTTPError, ProviderDeliveryError, OSError)):
                await runtime.connect(profile)
            assert (
                runtime.profile_status(profile.profile_id)
                is GatewayProfileRuntimeStatus.FAILED
            )
            assert attempts == (1 if immediate else 4)
            assert len(reporter.failures) == 1
            assert reporter.ready_generations == []


@pytest.mark.anyio
async def test_cancelling_initial_retry_releases_the_transport_and_allows_reconnect() -> (
    None
):
    attempts = 0
    second_entered = anyio.Event()
    held = anyio.Event()

    async def provider(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        if not request.url.path.endswith("getMe"):
            await held.wait()
            return httpx.Response(200, json={"ok": True, "result": []})
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("temporary failure", request=request)
        if attempts == 2:
            second_entered.set()
            await held.wait()
        return httpx.Response(200, json={"ok": True, "result": {"id": 1}})

    class Builder:
        def build(self, profile: GatewayProfile) -> TelegramAdapter:
            return TelegramAdapter(
                token="test-token",
                egress=configured_transport_egress(httpx.MockTransport(provider)),
            )

    class Ingress:
        async def ingest_provider_event(self, profile, event):
            return None

    profile = GatewayProfile(
        profile_id=GatewayProfileId("telegram:cancel-retry"),
        owner=IMProfileOwner.instance(),
        platform="telegram",
        connection_name="cancel-retry",
    )
    async with IMAdapterRuntime(builder=Builder(), ingress=Ingress()) as runtime:
        async with anyio.create_task_group() as connecting:
            connecting.start_soon(runtime.connect, profile)
            await second_entered.wait()
            connecting.cancel_scope.cancel()
        assert (
            runtime.profile_status(profile.profile_id)
            is GatewayProfileRuntimeStatus.FAILED
        )
        await runtime.connect(profile)
        assert (
            runtime.profile_status(profile.profile_id)
            is GatewayProfileRuntimeStatus.READY
        )
        assert attempts == 3
