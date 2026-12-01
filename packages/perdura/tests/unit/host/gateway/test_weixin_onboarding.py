"""Behaviour tests for the Weixin QR setup event stream."""

from __future__ import annotations

from pathlib import Path

import pytest
from perdura.abi.plugin.gateway import IMInteractiveLoginEventKind
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.weixin import provider as weixin_provider
from perdura.plugins.builtin.weixin.adapter import (
    WeixinQRChallenge,
    WeixinQRCredentials,
)


class _FakeWeixinQRLoginClient:
    def __init__(
        self,
        *,
        start_result: WeixinQRChallenge | Exception,
        confirmed_result: WeixinQRCredentials | None | Exception,
    ) -> None:
        self._start_result = start_result
        self._confirmed_result = confirmed_result

    async def start(self) -> WeixinQRChallenge:
        if isinstance(self._start_result, Exception):
            raise self._start_result
        return self._start_result

    async def wait_confirmed(
        self,
        challenge: WeixinQRChallenge,
    ) -> WeixinQRCredentials | None:
        del challenge
        if isinstance(self._confirmed_result, Exception):
            raise self._confirmed_result
        return self._confirmed_result


def _install_client(
    monkeypatch: pytest.MonkeyPatch,
    fake_client: _FakeWeixinQRLoginClient,
) -> None:
    monkeypatch.setattr(
        weixin_provider.adapter,
        "build_weixin_qr_login_client",
        lambda **_kwargs: fake_client,
    )


async def _collect(
    name: str,
    args: dict[str, object],
    checkpoint_dir: str,
):
    return [
        event
        async for event in weixin_provider.build_provider_spec(
            host_configured_egress
        ).run_setup_session(name, args, checkpoint_dir)
    ]


async def test_run_setup_session_waiting_and_expired_events_include_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_client(
        monkeypatch,
        _FakeWeixinQRLoginClient(
            start_result=WeixinQRChallenge(
                qrcode="qr-token",
                scan_url="scan-url",
                qr_artifact=str(tmp_path / "weixin-qr.txt"),
                expires_at=1_751_328_001_000,
            ),
            confirmed_result=None,
        ),
    )

    events = await _collect(
        "main", {"base_url": "https://ilink.example.test"}, str(tmp_path)
    )

    assert [event.kind for event in events] == [
        IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
        IMInteractiveLoginEventKind.EXPIRED,
    ]
    assert events[0].fields == {}
    assert events[1].fields == {}


async def test_run_setup_session_failure_events_include_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_client(
        monkeypatch,
        _FakeWeixinQRLoginClient(
            start_result=RuntimeError("startup failed"),
            confirmed_result=None,
        ),
    )

    start_failure_events = await _collect("main", {}, str(tmp_path))

    assert [event.kind for event in start_failure_events] == [
        IMInteractiveLoginEventKind.FAILED
    ]
    assert start_failure_events[0].fields == {}

    _install_client(
        monkeypatch,
        _FakeWeixinQRLoginClient(
            start_result=WeixinQRChallenge(
                qrcode="qr-token",
                scan_url="scan-url",
                qr_artifact=str(tmp_path / "weixin-qr.txt"),
                expires_at=1_751_328_001_000,
            ),
            confirmed_result=RuntimeError("confirm failed"),
        ),
    )

    confirm_failure_events = await _collect("main", {}, str(tmp_path))

    assert [event.kind for event in confirm_failure_events] == [
        IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
        IMInteractiveLoginEventKind.FAILED,
    ]
    assert confirm_failure_events[0].fields == {}
    assert confirm_failure_events[1].fields == {}


async def test_confirmed_qr_reports_the_bot_identity_separately_from_the_setup_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_client(
        monkeypatch,
        _FakeWeixinQRLoginClient(
            start_result=WeixinQRChallenge(
                qrcode="qr-token",
                scan_url="scan-url",
                qr_artifact=str(tmp_path / "qr.txt"),
                expires_at=1_751_328_001_000,
            ),
            confirmed_result=WeixinQRCredentials(
                account_id="provider-bot-42",
                token="test-only-token",
                base_url="https://ilink.example.test",
                user_id="setup-person-7",
            ),
        ),
    )
    events = await _collect("main", {}, str(tmp_path))
    credential_event = next(
        event
        for event in events
        if event.kind is IMInteractiveLoginEventKind.CREDENTIALS_READY
    )
    assert credential_event.account_identity is not None
    assert credential_event.account_identity.principal == "provider-bot-42"
    assert credential_event.authenticated_credential_fields == ("token",)
    assert credential_event.setup_principal == "setup-person-7"
