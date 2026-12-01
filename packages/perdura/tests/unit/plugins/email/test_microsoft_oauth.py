"""Microsoft token exchanges through a fake Host egress owner."""

from urllib.parse import parse_qs

import httpx
import pytest
from helpers.network_egress import configured_transport_egress
from perdura.abi.plugin.email_credentials import EmailRefreshGrant
from perdura.plugins.builtin.email.microsoft_oauth import (
    MicrosoftMailConfig,
    MicrosoftMailResource,
    MicrosoftOAuth,
    MicrosoftSignInError,
    MicrosoftSignInStatus,
    MicrosoftTokenSource,
)
from pytest import MonkeyPatch


class _TokenEndpoint:
    def __init__(self, *answers: tuple[int, dict[str, str | int]]) -> None:
        self.answers = iter(answers)
        self.requests: list[tuple[httpx.Request, dict[str, list[str]]]] = []
        self.egress = configured_transport_egress(httpx.MockTransport(self._respond))

    def _respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request, parse_qs(request.content.decode("ascii"))))
        status, payload = next(self.answers)
        return httpx.Response(status, json=payload)


_CHALLENGE = {
    "device_code": "private-device-value",
    "user_code": "ABCD-1234",
    "verification_uri": "https://www.microsoft.com/link",
    "expires_in": 900,
    "interval": 5,
}


async def _skip_wait(delay: float) -> None:
    assert delay >= 5


@pytest.mark.anyio
async def test_pending_login_and_rotated_refresh(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr("anyio.sleep", _skip_wait)
    endpoint = _TokenEndpoint(
        (200, _CHALLENGE),
        (400, {"error": "authorization_pending"}),
        (200, {"access_token": "first", "refresh_token": "original", "expires_in": 60}),
        (200, {"access_token": "second", "refresh_token": "rotated", "expires_in": 60}),
    )
    config = MicrosoftMailConfig()
    oauth = MicrosoftOAuth(config, endpoint.egress)
    challenge = await oauth.begin(MicrosoftMailResource.OUTLOOK)
    assert challenge.user_code == "ABCD-1234"
    assert challenge.verification_uri == "https://www.microsoft.com/link"
    assert challenge.device_code not in repr(challenge)
    tokens = await oauth.wait(challenge, MicrosoftMailResource.OUTLOOK)
    assert tokens.refresh_token == "original"
    rotated = await oauth.refresh(tokens.refresh_token, MicrosoftMailResource.OUTLOOK)
    assert rotated.refresh_token == "rotated"
    begin, pending, success, refresh = endpoint.requests
    assert str(begin[0].url) == f"{config.login_origin}/common/oauth2/v2.0/devicecode"
    assert begin[1]["client_id"] == [config.client_id]
    assert refresh[1]["scope"] == ["https://outlook.office.com/IMAP.AccessAsUser.All"]
    assert pending[0].url == success[0].url
    assert pending[1] == success[1]
    assert pending[1]["device_code"] == [challenge.device_code]
    assert pending[1]["scope"] == begin[1]["scope"]
    assert refresh[1]["grant_type"] == ["refresh_token"]
    assert set(begin[1]["scope"][0].split()) == {
        "https://outlook.office.com/IMAP.AccessAsUser.All",
        "offline_access",
        "openid",
        "profile",
    }
    assert refresh[1]["refresh_token"] == [tokens.refresh_token]
    assert "rotated" not in repr(rotated)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure", [MicrosoftSignInStatus.DECLINED, MicrosoftSignInStatus.EXPIRED]
)
async def test_terminal_sign_in_failure(
    monkeypatch: MonkeyPatch, failure: MicrosoftSignInStatus
) -> None:
    monkeypatch.setattr("anyio.sleep", _skip_wait)
    endpoint = _TokenEndpoint(
        (200, _CHALLENGE),
        (400, {"error": failure.value, "error_description": "private-device-value"}),
    )
    oauth = MicrosoftOAuth(MicrosoftMailConfig(), endpoint.egress)
    challenge = await oauth.begin(MicrosoftMailResource.OUTLOOK)
    with pytest.raises(MicrosoftSignInError) as caught:
        await oauth.wait(challenge, MicrosoftMailResource.OUTLOOK)
    assert caught.value.status is failure
    assert challenge.device_code not in str(caught.value)


@pytest.mark.anyio
async def test_refresh_reports_revoked_grant() -> None:
    refresh_token = "private-refresh-value"
    endpoint = _TokenEndpoint(
        (400, {"error": "invalid_grant", "error_description": refresh_token}),
    )
    oauth = MicrosoftOAuth(MicrosoftMailConfig(), endpoint.egress)
    with pytest.raises(MicrosoftSignInError) as caught:
        await oauth.refresh(refresh_token, MicrosoftMailResource.OUTLOOK)
    assert caught.value.status is MicrosoftSignInStatus.GRANT_REVOKED
    assert refresh_token not in str(caught.value)


@pytest.mark.anyio
async def test_mail_token_source_renews_once_before_cached_access_expires() -> None:
    endpoint = _TokenEndpoint(
        (200, {"access_token": "first-fixture", "expires_in": 60}),
        (
            200,
            {
                "access_token": "second-fixture",
                "refresh_token": "rotated-fixture",
                "expires_in": 60,
            },
        ),
    )
    current_time = 100.0
    stored = "original-fixture"

    async def load() -> str:
        return stored

    async def rotate(previous: str, replacement: str) -> None:
        nonlocal stored
        assert previous == stored
        stored = replacement

    async def invalidate(_previous: str) -> None:
        raise AssertionError("This grant is active")

    source = MicrosoftTokenSource(
        MicrosoftOAuth(MicrosoftMailConfig(), endpoint.egress),
        EmailRefreshGrant(load, rotate, invalidate),
        timeout_seconds=5,
        clock=lambda: current_time,
    )
    outlook = MicrosoftMailResource.OUTLOOK
    initial = await source.access(outlook)
    current_time = 153
    assert await source.access(outlook) == initial
    current_time = 155
    renewed = await source.access(outlook)
    assert renewed != initial
    assert await source.access(outlook) == renewed
    assert len(endpoint.requests) == 2
    assert stored == "rotated-fixture"
