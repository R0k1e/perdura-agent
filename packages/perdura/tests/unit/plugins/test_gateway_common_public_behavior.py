from __future__ import annotations

from dataclasses import dataclass

import httpx
import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from perdura.abi.plugin.gateway import IMSendRequest, QueueBackpressurePolicy
from perdura.abi.plugin.security import OpaqueSecretRef, SubstitutedArguments
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.gateway.common.attachments import MAX_INGRESS_BYTES
from perdura.plugins.gateway.common.provider_helpers import (
    bool_arg,
    int_arg,
    optional_path_str,
    optional_str,
    require_str,
    resolve_optional_persisted_secret_arg,
    secret_arg,
    setup_field,
)
from perdura.plugins.gateway.common.tencent_text import (
    TencentTextGatewayAdapter,
    apply_tencent_file_size_limits,
    decrypt_tencent_file_bytes,
    detect_tencent_media_type,
    extract_tencent_text,
    normalize_https_base_url,
    parse_tencent_text_message,
)


@dataclass(frozen=True)
class _QueueConfig:
    maxsize: int = 2
    backpressure_policy: QueueBackpressurePolicy = QueueBackpressurePolicy.BLOCK


class _Secrets:
    def resolve_allowed(
        self,
        value: object,
        *,
        sink: str,
        encode: object = None,
    ) -> SubstitutedArguments:
        del sink, encode
        if isinstance(value, OpaqueSecretRef):
            return SubstitutedArguments(value=f"filled:{value.name}", credentials=())
        if isinstance(value, str):
            return SubstitutedArguments(value=value, credentials=())
        raise TypeError(f"unexpected secret argument: {type(value).__qualname__}")


def test_im_provider_argument_contracts(tmp_path) -> None:
    assert require_str({"name": "demo"}, "name", caller="test") == "demo"
    with pytest.raises(ValueError, match="name is required"):
        require_str({}, "name", caller="test")
    assert optional_str({}, "name") == ""
    assert optional_path_str({"path": str(tmp_path)}, "path") == str(tmp_path)
    assert int_arg({}, "count", 3) == 3
    assert int_arg({"count": "4"}, "count", 3) == 4
    with pytest.raises(TypeError, match="must be an integer"):
        int_arg({"count": {}}, "count", 3)

    for raw in (True, "true", "YES", "1", "on"):
        assert bool_arg({"enabled": raw}, "enabled", False)
    for raw in (False, "false", "NO", "0", "off"):
        assert not bool_arg({"enabled": raw}, "enabled", True)
    with pytest.raises(TypeError, match="must be a boolean"):
        bool_arg({"enabled": "sometimes"}, "enabled", False)

    field = setup_field(
        "token",
        "Token",
        "Create a token",
        required=True,
        secret=True,
        advanced=True,
        source_url="https://example.test/token",
        validation_hint="non-empty",
    )
    assert field.required and field.secret and field.advanced
    opaque = OpaqueSecretRef(name="token")
    assert secret_arg({"token": opaque}, "token", caller="test") == opaque
    dumped = opaque.model_dump(mode="json")
    assert secret_arg({"token": dumped}, "token", caller="test") == dumped
    with pytest.raises(ValueError, match="token is required"):
        secret_arg({}, "token", caller="test")
    with pytest.raises(TypeError, match="OpaqueSecretRef"):
        secret_arg({"token": 1}, "token", caller="test")
    resolver = _Secrets()
    assert (
        resolve_optional_persisted_secret_arg({}, "token", secret_resolver=resolver)
        == ""
    )
    assert (
        resolve_optional_persisted_secret_arg(
            {"token": "value"}, "token", secret_resolver=resolver
        )
        == "value"
    )
    assert (
        resolve_optional_persisted_secret_arg(
            {"token": OpaqueSecretRef(name="token")},
            "token",
            secret_resolver=resolver,
        )
        == "filled:token"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    (
        ("", ""),
        ("example.test/", "https://example.test"),
        (" http://example.test/path/ ", "http://example.test/path"),
        ("https://example.test", "https://example.test"),
    ),
)
def test_tencent_base_url_and_media_contracts(raw: str, expected: str) -> None:
    assert normalize_https_base_url(raw) == expected
    assert detect_tencent_media_type("image/png; charset=binary") == "image"
    assert detect_tencent_media_type("video/mp4") == "video"
    assert detect_tencent_media_type("audio/amr") == "voice"
    assert detect_tencent_media_type("application/pdf") == "file"


def test_tencent_text_parsing_and_size_contracts() -> None:
    assert extract_tencent_text({"text": " hello ", "quote": " prior "}) == (
        "hello",
        "prior",
    )
    assert extract_tencent_text(
        {
            "body": [
                {"type": "text", "text": "first"},
                {"type": "quote", "content": "quoted"},
                "ignored",
                {"type": "text", "text": "second"},
            ]
        }
    ) == ("first\nsecond", "quoted")
    assert extract_tencent_text({}) == ("", None)

    event = parse_tencent_text_message(
        {
            "content": "hello",
            "conversation_id": "chat-1",
            "sender_id": "user-1",
            "sender_name": "User",
        }
    )
    assert event is not None
    assert (event.chat_id, event.sender_id, event.text) == (
        "chat-1",
        "user-1",
        "hello",
    )
    assert parse_tencent_text_message({"text": "missing identities"}) is None

    assert apply_tencent_file_size_limits(10, "voice", "audio/amr") == {
        "media_type": "voice",
        "note": "",
    }
    downgraded = apply_tencent_file_size_limits(10, "voice", "audio/silk")
    assert downgraded["media_type"] == "file"
    assert "AMR" in str(downgraded["note"])
    with pytest.raises(ValueError, match="20MB"):
        apply_tencent_file_size_limits(
            MAX_INGRESS_BYTES + 1, "file", "application/octet-stream"
        )


def test_tencent_file_decryption_contract() -> None:
    key = b"0123456789abcdef"
    plaintext = b"payload" + bytes([9]) * 9
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key)).encryptor()
    encrypted = encryptor.update(plaintext) + encryptor.finalize()

    assert decrypt_tencent_file_bytes(encrypted, key) == b"payload"
    assert decrypt_tencent_file_bytes(b"", key) == b""
    with pytest.raises(ValueError, match="AES key length"):
        decrypt_tencent_file_bytes(encrypted, b"short")
    with pytest.raises(ValueError, match="block-aligned"):
        decrypt_tencent_file_bytes(b"short", key)


@pytest.mark.anyio
async def test_tencent_gateway_public_connection_and_send_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(
        "perdura.plugins.gateway.common.tencent_text.host_configured_client",
        lambda _egress, _url, **_kwargs: client,
    )
    adapter = TencentTextGatewayAdapter(
        egress=host_configured_egress,
        bot_id="bot",
        secret="secret",  # pragma: allowlist secret
        base_url="gateway.example.test",
        connection_name="default",
        queue_config=_QueueConfig(),
    )

    with pytest.raises(RuntimeError, match="not connected"):
        await adapter.send(IMSendRequest(chat_id="chat-1", text="before connect"))
    await adapter.connect()
    result = await adapter.send(IMSendRequest(chat_id="chat-1", text="hello"))
    await adapter.disconnect()
    event_stream = adapter.events()
    with pytest.raises(StopAsyncIteration):
        await anext(event_stream)
    await adapter.disconnect()

    assert result.message_ref is not None
    assert result.message_ref.chat_id == "chat-1"
    assert len(requests) == 1
    assert all(request.url.scheme == "https" for request in requests)

    for kwargs, expected in (
        ({"secret": "secret"}, "bot_id is required"),  # pragma: allowlist secret
        ({"bot_id": "bot"}, "secret is required"),
    ):
        invalid = TencentTextGatewayAdapter(
            egress=host_configured_egress,
            **kwargs,
            queue_config=_QueueConfig(),
        )
        with pytest.raises(ValueError, match=expected):
            await invalid.connect()
