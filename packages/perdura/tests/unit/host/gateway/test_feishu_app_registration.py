"""Behaviour tests for the Feishu/Lark app-registration device flow.

Standalone: the egress owner this flow asks for is answered with an
``httpx.MockTransport`` client, so the test exercises request encoding and
response interpretation without any network, spec file, or loader context.
"""

from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import parse_qsl

import httpx
import pytest
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu import app_registration as ar
from perdura.plugins.builtin.feishu.app_registration import (
    FeishuAppRegistration,
    FeishuBrand,
    RegisterChallenge,
    RegisterPollState,
)
from returns.result import Failure, Success


class _Endpoint:
    """Scriptable stand-in for ``/oauth/v1/app/registration``."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.init_response: tuple[int, dict[str, object]] = (
            200,
            {"supported_auth_methods": ["client_secret"]},
        )
        self.begin_response: tuple[int, dict[str, object]] = (
            200,
            {
                "device_code": "DC-1",
                "verification_uri_complete": "https://accounts.feishu.cn/o/auth?a=1",
                "interval": 0,
                "expire_in": 600,
            },
        )
        self.poll_script: list[tuple[int, dict[str, object]]] = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        form = dict(parse_qsl(request.content.decode("utf-8")))
        self.requests.append((request.url.host, form))
        action = form.get("action", "")
        if action == "init":
            return httpx.Response(self.init_response[0], json=self.init_response[1])
        if action == "begin":
            return httpx.Response(self.begin_response[0], json=self.begin_response[1])
        if action == "poll":
            polls = [item for item in self.requests if item[1].get("action") == "poll"]
            index = min(len(polls) - 1, len(self.poll_script) - 1)
            status, body = self.poll_script[index]
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": "unknown_action"})

    @property
    def poll_hosts(self) -> list[str]:
        return [host for host, form in self.requests if form.get("action") == "poll"]


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Endpoint]:
    target = _Endpoint()

    def _factory(_egress: object, _url: str, **_kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(target._handle))

    monkeypatch.setattr(ar, "host_configured_client", _factory)
    yield target


def _challenge() -> RegisterChallenge:
    return RegisterChallenge(
        device_code="DC-1",
        verification_uri_complete="https://accounts.feishu.cn/o/auth?a=1&from=onboard",
        interval_s=0,
        expires_in_s=600,
    )


async def test_begin_encodes_init_then_begin_params(endpoint: _Endpoint) -> None:
    result = await FeishuAppRegistration(egress=host_configured_egress).begin()

    assert isinstance(result, Success)
    actions = [form.get("action") for _host, form in endpoint.requests]
    assert actions == ["init", "begin"]
    begin_form = endpoint.requests[1][1]
    assert begin_form["archetype"] == "PersonalAgent"
    assert begin_form["auth_method"] == "client_secret"
    assert begin_form["request_user_info"] == "open_id"
    assert endpoint.requests[0][0] == "accounts.feishu.cn"


async def test_begin_appends_from_onboard_and_parses_timing(
    endpoint: _Endpoint,
) -> None:
    endpoint.begin_response = (
        200,
        {
            "device_code": "DC-9",
            "verification_uri_complete": "https://accounts.feishu.cn/o/auth?a=1",
            "interval": 7,
            "expire_in": 123,
        },
    )

    challenge = (
        await FeishuAppRegistration(egress=host_configured_egress).begin()
    ).unwrap()

    query = dict(parse_qsl(challenge.verification_uri_complete.split("?", 1)[1]))
    assert query["from"] == "onboard"
    assert challenge.interval_s == 7
    assert challenge.expires_in_s == 123


async def test_begin_fails_when_client_secret_unsupported(
    endpoint: _Endpoint,
) -> None:
    endpoint.init_response = (200, {"supported_auth_methods": ["qr_only"]})

    result = await FeishuAppRegistration(egress=host_configured_egress).begin()

    assert isinstance(result, Failure)
    error = result.failure()
    assert "client_secret" in error.reason
    assert error.location == "FeishuAppRegistration.begin"


async def test_begin_fails_when_device_code_missing(endpoint: _Endpoint) -> None:
    endpoint.begin_response = (200, {"verification_uri_complete": "https://x/y"})

    result = await FeishuAppRegistration(egress=host_configured_egress).begin()

    assert isinstance(result, Failure)
    assert "device_code" in result.failure().reason


async def test_poll_confirmed_maps_credentials(endpoint: _Endpoint) -> None:
    endpoint.poll_script = [
        (
            200,
            {
                "client_id": "cli_app123",
                "client_secret": "secret456",
                "user_info": {"open_id": "ou_789", "tenant_brand": "feishu"},
            },
        )
    ]

    result = await FeishuAppRegistration(egress=host_configured_egress).poll(
        _challenge()
    )

    poll = result.unwrap()
    assert poll.state is RegisterPollState.CONFIRMED
    assert poll.app is not None
    assert poll.app.app_id == "cli_app123"
    assert poll.app.app_secret == "secret456"
    assert poll.app.open_id == "ou_789"


@pytest.mark.parametrize(
    ("error_code", "expected_state"),
    [
        ("authorization_pending", RegisterPollState.PENDING),
        ("slow_down", RegisterPollState.PENDING),
        ("access_denied", RegisterPollState.DENIED),
        ("expired_token", RegisterPollState.EXPIRED),
    ],
)
async def test_poll_maps_known_states(
    endpoint: _Endpoint,
    error_code: str,
    expected_state: RegisterPollState,
) -> None:
    endpoint.poll_script = [(400, {"error": error_code})]

    poll = (
        await FeishuAppRegistration(egress=host_configured_egress).poll(_challenge())
    ).unwrap()

    assert poll.state is expected_state
    assert poll.app is None


async def test_poll_unknown_error_is_structured_failure(endpoint: _Endpoint) -> None:
    endpoint.poll_script = [(400, {"error": "teapot", "error_description": "no go"})]

    result = await FeishuAppRegistration(egress=host_configured_egress).poll(
        _challenge()
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert "teapot" in error.reason
    assert "no go" in error.context
    assert error.location == "FeishuAppRegistration.poll"


async def test_poll_switches_domain_for_lark_tenant(endpoint: _Endpoint) -> None:
    endpoint.poll_script = [
        (200, {"user_info": {"tenant_brand": "lark"}}),
        (
            200,
            {
                "client_id": "cli_lark",
                "client_secret": "lark_secret",
                "user_info": {"open_id": "ou_lark", "tenant_brand": "lark"},
            },
        ),
    ]

    reg = FeishuAppRegistration(egress=host_configured_egress, brand=FeishuBrand.FEISHU)
    poll = (await reg.poll(_challenge())).unwrap()

    assert endpoint.poll_hosts == ["accounts.feishu.cn", "accounts.larksuite.com"]
    assert reg.brand is FeishuBrand.LARK
    assert poll.state is RegisterPollState.CONFIRMED


async def test_transport_error_is_structured_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom_factory(
        _egress: object, _url: str, **_kwargs: object
    ) -> httpx.AsyncClient:
        def _raise(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        return httpx.AsyncClient(transport=httpx.MockTransport(_raise))

    monkeypatch.setattr(ar, "host_configured_client", _boom_factory)

    result = await FeishuAppRegistration(egress=host_configured_egress).poll(
        _challenge()
    )

    assert isinstance(result, Failure)
    error = result.failure()
    assert "transport error" in error.reason
    assert "action='poll'" in error.context
