"""QR onboarding finalize and the restore of secrets the profile stored.

Finalize and the detached setup task normalize failures to a terminal FAILED
session. A profile persisted by onboarding restores its secrets from the same
store, including Feishu and Weixin.

The QR flow is driven through the public SetupService with scripted
app-registration and connectivity. Restore reads the committed config through
InstanceIMAdapterConfig and SecretResolver.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path

import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.gateway_plugins import (
    await_gateway_terminal_state,
    build_gateway_onboarding_harness,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMAccountPermissionIdentity,
    IMConnectivityLevel,
    IMConnectivityProof,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IngressQueuesConfig,
    gateway_profile_id,
)
from perdura.abi.plugin.gateway_catalog import build_restored_im_adapter
from perdura.abi.plugin.im_profile import IMPluginConfig, IMProfileUpsertRequest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.app.config.service import resolve_instance_secret_value
from perdura.app.plugin_host.runtime_config_binding import InstanceIMAdapterConfig
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.secret_reads import with_secrets
from perdura.contracts.dashboard.setup import (
    ModelEntryPatch,
    ModelSettingsPatch,
    SetupConfigPatch,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import OperationId, PluginName
from returns.result import Success

_REGISTRATION = builtin_plugin_module("feishu", "app_registration")
_CHALLENGE = _REGISTRATION.RegisterChallenge(
    device_code="DC-1",
    verification_uri_complete="https://accounts.feishu.cn/o/auth?a=1",
    interval_s=0,
    expires_in_s=30,
)
_APP = _REGISTRATION.RegisteredApp(
    app_id="cli_app", app_secret="s3cret", open_id="ou_owner"
)


class _FakeRegistration:
    async def begin(self):
        return Success(_CHALLENGE)

    async def poll(self, _challenge):
        return Success(
            _REGISTRATION.RegisterPoll(
                state=_REGISTRATION.RegisterPollState.CONFIRMED, app=_APP
            )
        )


def _install_confirmed_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        builtin_plugin_module("feishu", "provider"),
        "FeishuAppRegistration",
        lambda **_kwargs: _FakeRegistration(),
    )


def _install_passing_verify(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(_app_id: str, _app_secret: str):
        return Success(
            IMConnectivityProof(
                authenticated_credential_fields=("app_secret",),
                level=IMConnectivityLevel.CREDENTIAL_VALID,
                account_identity=IMAccountPermissionIdentity(
                    principal=_app_id, service="https://open.feishu.cn"
                ),
                summary="verified",
            )
        )

    monkeypatch.setattr(
        builtin_plugin_module("feishu", "live_adapter"),
        "verify_feishu_connectivity",
        _ok,
    )


@pytest.mark.anyio
async def test_successful_qr_onboarding_reaches_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    _install_confirmed_registration(monkeypatch)
    _install_passing_verify(monkeypatch)

    class _Activator:
        async def activate(
            self,
            profile: GatewayProfile,
            *,
            owner: IMProfileOwner,
            operation_id: OperationId,
        ) -> None:
            assert owner == IMProfileOwner.instance()
            assert profile.profile_id == gateway_profile_id(owner, "feishu", "work")
            assert str(operation_id).startswith("gateway-profile-activation:")
            assert (
                await harness.service.im_profile_snapshot(
                    "feishu", "work", owner=IMProfileOwner.instance()
                )
                is not None
            )

    harness.service.bind_profile_activator(_Activator())

    started = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform="feishu", name="work", owner=IMProfileOwner.instance()
        )
    )
    terminal = await await_gateway_terminal_state(harness.service, started.session_id)

    assert terminal.state is IMSetupSessionState.COMPLETED
    stored = harness.actor.state.plugins.config_for(PluginName("feishu"))
    assert stored is not None
    profile = next(
        profile
        for profile in IMPluginConfig.model_validate(stored.values).profiles
        if profile.name == "work"
    )
    assert profile.account_identity is not None
    assert profile.account_identity.principal == _APP.app_id
    assert profile.setup_principal == _APP.open_id


@pytest.mark.anyio
async def test_runtime_start_failure_marks_session_failed_not_wedged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    _install_confirmed_registration(monkeypatch)
    _install_passing_verify(monkeypatch)

    class _FailingActivator:
        async def activate(
            self,
            profile: GatewayProfile,
            *,
            owner: IMProfileOwner,
            operation_id: OperationId,
        ) -> None:
            del profile, owner, operation_id
            raise RuntimeError("runtime refused to start")

    harness.service.bind_profile_activator(_FailingActivator())

    started = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform="feishu", name="work", owner=IMProfileOwner.instance()
        )
    )
    terminal = await await_gateway_terminal_state(harness.service, started.session_id)

    assert terminal.state is IMSetupSessionState.FAILED
    assert terminal.state is not IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION
    assert terminal.guide == "connect_profile"


@pytest.mark.anyio
async def test_setup_task_exception_does_not_wedge_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    _install_confirmed_registration(monkeypatch)

    async def _raising_verify(_app_id: str, _app_secret: str):
        raise RuntimeError("verify blew up unexpectedly")

    monkeypatch.setattr(
        builtin_plugin_module("feishu", "live_adapter"),
        "verify_feishu_connectivity",
        _raising_verify,
    )

    class _Activator:
        async def activate(
            self,
            profile: GatewayProfile,
            *,
            owner: IMProfileOwner,
            operation_id: OperationId,
        ) -> None:
            del profile, owner, operation_id

    harness.service.bind_profile_activator(_Activator())

    started = await harness.service.start_gateway_session(
        IMSetupSessionStartRequest(
            platform="feishu", name="work", owner=IMProfileOwner.instance()
        )
    )
    terminal = await await_gateway_terminal_state(harness.service, started.session_id)

    assert terminal.state is IMSetupSessionState.FAILED


# --- folded from test_gateway_onboarding_restore_roundtrip.py ---


@dataclass(frozen=True)
class _Committed:
    values: dict[str, object]


@dataclass(frozen=True)
class _FakePlugins:
    committed: _Committed

    def config_for(self, name: object) -> _Committed:
        del name
        return self.committed


@dataclass(frozen=True)
class _FakeState:
    plugins: _FakePlugins


@dataclass(frozen=True)
class _FakeRuntime:
    state: _FakeState


def _restore_config(harness, platform: str, name: str) -> InstanceIMAdapterConfig:
    committed = _Committed(
        values=harness.plugin_configs.read(platform, owner=IMProfileOwner.instance())
    )
    runtime = _FakeRuntime(_FakeState(_FakePlugins(committed)))
    resolver = SecretResolver(
        resolve_instance_secret=lambda secret_name: resolve_instance_secret_value(
            backend=harness.backend,
            instance_state=harness.actor.state,
            name=secret_name,
        )
    )
    return InstanceIMAdapterConfig(runtime=runtime, resolver=resolver)


def _profile(platform: str, name: str) -> GatewayProfile:
    owner = IMProfileOwner.instance()
    return GatewayProfile(
        profile_id=gateway_profile_id(owner, platform, name),
        owner=owner,
        platform=platform,
        connection_name=name,
    )


@pytest.mark.anyio
async def test_restore_config_exposes_secret_as_resolvable_reference(
    tmp_path: Path,
) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    await harness.service.upsert_im_profile(
        IMProfileUpsertRequest(
            platform="feishu",
            name="work",
            owner=IMProfileOwner.instance(),
            fields={"app_id": "cli_app", "app_secret": "s3cret", "brand": "lark"},
        )
    )

    config = _restore_config(harness, "feishu", "work")
    restored = config.restored_config(_profile("feishu", "work"))

    assert restored["app_id"] == "cli_app"
    assert restored["brand"] == "lark"
    assert isinstance(restored["app_secret"], dict)
    read = partial(config.secret_resolver.resolve_secret_arg, restored["app_secret"])
    assert await with_secrets(read) == "s3cret"


@pytest.mark.anyio
async def test_building_restored_feishu_adapter_no_longer_requires_missing_secret(
    tmp_path: Path,
) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    await harness.service.upsert_im_profile(
        IMProfileUpsertRequest(
            platform="feishu",
            name="work",
            owner=IMProfileOwner.instance(),
            fields={"app_id": "cli_app", "app_secret": "s3cret", "brand": "lark"},
        )
    )

    config = _restore_config(harness, "feishu", "work")
    restored = config.restored_config(_profile("feishu", "work"))

    adapter = await with_secrets(
        partial(
            build_restored_im_adapter,
            harness.registry,
            "feishu",
            restored,
            secret_resolver=config.secret_resolver,
            ingress_queues=IngressQueuesConfig(),
            connection_name="work",
        )
    )
    assert adapter is not None


@pytest.mark.anyio
async def test_restore_is_provider_agnostic_for_weixin(tmp_path: Path) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    await harness.service.upsert_im_profile(
        IMProfileUpsertRequest(
            platform="weixin",
            name="work",
            owner=IMProfileOwner.instance(),
            fields={"account_id": "acct-1", "token": "bot-token"},
        )
    )

    config = _restore_config(harness, "weixin", "work")
    restored = config.restored_config(_profile("weixin", "work"))
    read = partial(config.secret_resolver.resolve_secret_arg, restored["token"])
    assert await with_secrets(read) == "bot-token"

    adapter = await with_secrets(
        partial(
            build_restored_im_adapter,
            harness.registry,
            "weixin",
            restored,
            secret_resolver=config.secret_resolver,
            ingress_queues=IngressQueuesConfig(),
            connection_name="work",
        )
    )
    assert adapter is not None


@pytest.mark.anyio
async def test_a_removed_account_is_added_again_without_its_old_secret(
    tmp_path: Path,
) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    owner = IMProfileOwner.instance()
    fields = {"app_id": "cli_app", "app_secret": "s3cret", "brand": "lark"}
    account = IMProfileUpsertRequest(
        platform="feishu", name="work", owner=owner, fields=fields
    )

    def configured() -> list[tuple[str, list[str]]]:
        values = harness.plugin_configs.read("feishu", owner=owner)
        return [
            (item.name, list(item.secret_refs))
            for item in IMPluginConfig.model_validate(values).profiles
        ]

    for removal in ("first", "second"):
        await harness.service.upsert_im_profile(account)
        assert configured() == [("work", ["app_secret"])]
        await harness.plugin_configs.write(
            "feishu",
            {"profiles": []},
            IdempotencyKey(f"{removal}-removal"),
            owner=owner,
        )
        assert configured() == []

    await harness.service.upsert_im_profile(
        account.model_copy(update={"fields": {"app_id": "cli_app", "brand": "lark"}})
    )
    assert configured() == [("work", [])]


@pytest.mark.anyio
async def test_an_earlier_default_model_can_be_chosen_again(tmp_path: Path) -> None:
    harness = build_gateway_onboarding_harness(tmp_path)
    models = tuple(
        ModelEntryPatch(
            model_id=name,
            model_name=name,
            protocol="openai",
            api_base="https://models.invalid/v1",
        )
        for name in ("one", "two")
    )

    for chosen in ("one", "two", "one"):
        await harness.service.apply_config(
            SetupConfigPatch(
                models=ModelSettingsPatch(default_model_id=chosen, models=models)
            )
        )
        assert harness.actor.state.settings.default_model_id == chosen
