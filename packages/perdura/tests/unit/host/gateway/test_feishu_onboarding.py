"""Behaviour tests for the dual-path Feishu provider onboarding hooks.
Standalone: the app-registration client is replaced with a scripted fake, so the
provider's setup event stream and credential-source branching are exercised
without network or a real device flow.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.builtin_plugins import builtin_implementations
from perdura.abi.plugin.gateway import (
    IMConnectivityLevel,
    IMInteractiveLoginEvent,
    IMInteractiveLoginEventKind,
    IMSetupMode,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.feishu import adapter as feishu_adapter
from perdura.plugins.builtin.feishu import provider as feishu_provider
from perdura.plugins.builtin.feishu.app_registration import (
    RegisterChallenge,
    RegisteredApp,
    RegisterPoll,
    RegisterPollState,
)
from returns.result import Failure, Result, Success

_CHALLENGE = RegisterChallenge(
    device_code="DC-1",
    verification_uri_complete="https://accounts.feishu.cn/o/auth?a=1&from=onboard",
    interval_s=0,
    expires_in_s=5,
)
_APP = RegisteredApp(app_id="cli_app", app_secret="secret", open_id="ou_owner")


class _FakeRegistration:
    def __init__(
        self,
        *,
        begin_result: Result[RegisterChallenge, object],
        poll_results: list[Result[RegisterPoll, object]],
    ) -> None:
        self._begin_result = begin_result
        self._poll_results = poll_results
        self._index = 0

    async def begin(self) -> Result[RegisterChallenge, object]:
        return self._begin_result

    async def poll(self, _challenge: RegisterChallenge) -> Result[RegisterPoll, object]:
        result = self._poll_results[min(self._index, len(self._poll_results) - 1)]
        self._index += 1
        return result


def _install_registration(
    monkeypatch: pytest.MonkeyPatch, fake: _FakeRegistration
) -> None:
    monkeypatch.setattr(
        feishu_provider,
        "FeishuAppRegistration",
        lambda **_kwargs: fake,
    )


async def _collect(
    name: str, args: dict[str, object], checkpoint_dir: str
) -> list[IMInteractiveLoginEvent]:
    return [
        event
        async for event in feishu_provider.build_provider_spec(
            host_configured_egress, builtin_implementations("feishu")
        ).run_setup_session(name, args, checkpoint_dir)
    ]


# ── INV-P0 / INV-P1-manual: credential-source branching ───────────────────────


def test_needs_interactive_login_true_without_credentials() -> None:
    assert (
        feishu_provider.build_provider_spec(
            host_configured_egress, builtin_implementations("feishu")
        ).needs_interactive_login({})
        is True
    )
    assert (
        feishu_provider.build_provider_spec(
            host_configured_egress, builtin_implementations("feishu")
        ).needs_interactive_login({"app_id": "a"})
        is True
    )


def test_needs_interactive_login_false_with_credentials() -> None:
    assert (
        feishu_provider.build_provider_spec(
            host_configured_egress, builtin_implementations("feishu")
        ).needs_interactive_login({"app_id": "a", "app_secret": "b"})
        is False
    )


def test_provider_spec_registers_qr_dual_path() -> None:
    spec = feishu_provider.build_provider_spec(
        host_configured_egress, builtin_implementations("feishu")
    )
    assert spec.setup_mode == IMSetupMode.QR
    assert spec.needs_interactive_login is not None
    assert spec.run_setup_session is not None
    fields = {field.key: field for field in spec.setup_fields}
    assert fields["app_id"].required is False and fields["app_id"].advanced is True
    assert fields["app_secret"].required is False and fields["app_secret"].secret
    # The scanner is recorded as the setup person, never as an editable field.
    assert "open_id" not in fields


# ── INV-P1 / INV-P2: QR session yields scan then credentials ──────────────────


async def test_run_setup_session_scan_then_credentials_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(feishu_provider.time, "time", lambda: 1_751_328_000.0)
    _install_registration(
        monkeypatch,
        _FakeRegistration(
            begin_result=Success(_CHALLENGE),
            poll_results=[
                Success(RegisterPoll(state=RegisterPollState.PENDING)),
                Success(RegisterPoll(state=RegisterPollState.CONFIRMED, app=_APP)),
            ],
        ),
    )

    events = await _collect("main", {}, str(tmp_path))

    assert [event.kind for event in events] == [
        IMInteractiveLoginEventKind.WAITING_FOR_SCAN,
        IMInteractiveLoginEventKind.CREDENTIALS_READY,
    ]
    scan = events[0]
    assert scan.qr_content == _CHALLENGE.verification_uri_complete
    assert scan.expire_at == 1_751_328_005_000
    assert scan.qr_artifact is not None
    artifact_path = Path(scan.qr_artifact)
    assert artifact_path.is_file()
    assert artifact_path.read_bytes().lstrip().startswith(b"<?xml")
    credentials = events[1]
    assert credentials.fields == {"app_id": "cli_app", "app_secret": "secret"}
    assert credentials.setup_principal == "ou_owner"


async def test_run_setup_session_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_registration(
        monkeypatch,
        _FakeRegistration(
            begin_result=Success(_CHALLENGE),
            poll_results=[Success(RegisterPoll(state=RegisterPollState.EXPIRED))],
        ),
    )

    events = await _collect("main", {}, str(tmp_path))

    assert events[-1].kind == IMInteractiveLoginEventKind.EXPIRED


async def test_run_setup_session_denied_is_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_registration(
        monkeypatch,
        _FakeRegistration(
            begin_result=Success(_CHALLENGE),
            poll_results=[Success(RegisterPoll(state=RegisterPollState.DENIED))],
        ),
    )

    events = await _collect("main", {}, str(tmp_path))

    assert events[-1].kind == IMInteractiveLoginEventKind.FAILED


async def test_run_setup_session_begin_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_registration(
        monkeypatch,
        _FakeRegistration(
            begin_result=Failure(RuntimeError("endpoint down")),
            poll_results=[],
        ),
    )

    events = await _collect("main", {}, str(tmp_path))

    assert [event.kind for event in events] == [IMInteractiveLoginEventKind.FAILED]


async def test_run_setup_session_deadline_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expired_immediately = RegisterChallenge(
        device_code="DC-1",
        verification_uri_complete="https://accounts.feishu.cn/o/auth?from=onboard",
        interval_s=0,
        expires_in_s=0,
    )
    _install_registration(
        monkeypatch,
        _FakeRegistration(
            begin_result=Success(expired_immediately),
            poll_results=[
                Success(RegisterPoll(state=RegisterPollState.CONFIRMED, app=_APP))
            ],
        ),
    )

    events = await _collect("main", {}, str(tmp_path))

    assert events[-1].kind == IMInteractiveLoginEventKind.EXPIRED


@pytest.mark.parametrize("chat_scope", [False, True])
def test_connectivity_proof_identifies_the_application_authenticated_by_token_exchange(
    monkeypatch: pytest.MonkeyPatch, chat_scope: bool
) -> None:
    client = MagicMock()
    client.auth.v3.tenant_access_token.internal.return_value.success.return_value = True
    client.im.v1.chat.list.return_value.success.return_value = chat_scope
    client.im.v1.chat.list.return_value.data.items = []
    client.im.v1.chat.list.return_value.code = 999
    builder = MagicMock()
    builder.app_id.return_value = builder
    builder.app_secret.return_value = builder
    builder.log_level.return_value = builder
    builder.build.return_value = client
    monkeypatch.setattr(feishu_adapter.lark.Client, "builder", lambda: builder)
    result = asyncio.run(
        feishu_adapter.verify_feishu_connectivity(
            "cli_authenticated", "test-only-secret"
        )
    )
    assert isinstance(result, Success)
    proof = result.unwrap()
    assert proof.account_identity is not None
    assert proof.account_identity.principal == "cli_authenticated"
    assert proof.authenticated_credential_fields == ("app_secret",)
    assert proof.account_identity.service == "https://open.feishu.cn"
    assert proof.level is (
        IMConnectivityLevel.SCOPE_VERIFIED
        if chat_scope
        else IMConnectivityLevel.CREDENTIAL_VALID
    )
