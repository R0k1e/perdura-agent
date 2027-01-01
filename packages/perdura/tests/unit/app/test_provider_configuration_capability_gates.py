"""ACE-006: `set_provider` rejects a request a protocol's capability does not
support, instead of silently accepting and ignoring it.

The real registered protocols (litellm-backed, openai-codex, claude-code) all
support both `api_base` and `stream=False` after this member's fixes, so the
rejection branches themselves need a fake capability that withholds one --
this is a focused unit test of `ProviderConfigurationService.set_provider`
against the `ProviderRegistrySource`/`ProviderCapabilitySource` Protocols it
already depends on, not a second capability-resolution mechanism.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import get_ident
from typing import cast
from uuid import uuid4

import pytest
from perdura.abi.plugin.provider import (
    ProviderAuthStatus,
    ProviderCredentialMode,
    ProviderLoginStatus,
    ProviderModelPrice,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
    ValidationBoundaryError,
)
from perdura.app.config.scoped_settings import ScopedSettingsPatch
from perdura.app.provider_configuration import ProviderSetRequest
from perdura.app.provider_configuration_service import ProviderConfigurationService
from perdura.app.settings_use_cases import InstanceSettingsRuntime
from perdura.bootstrap.settings_command import open_settings_command
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelEntryView,
    ModelSettingsView,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import PrincipalId, RequestId
from returns.result import Failure, Success


def _mutation_context() -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId(uuid4().hex),
            principal_id=PrincipalId("provider-capability-gate-test"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.LOCAL_CLI,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(uuid4().hex),
    )


@dataclass(frozen=True)
class _FakeCapability:
    supports_custom_base_url: bool = False
    supports_non_streaming: bool = False
    credential_mode: ProviderCredentialMode = ProviderCredentialMode.API_KEY
    requires_api_key: bool | None = False
    login_hint: str = ""
    default_base_url: str | None = None
    auth_status_provider: Callable[[], ProviderAuthStatus] | None = None

    def resolve_default_base_url(self) -> str | None:
        return self.default_base_url

    def descriptor(self) -> object:
        raise AssertionError(
            "descriptor() is only read for LOCAL_SUBSCRIPTION providers; "
            "this fake never declares that mode"
        )


class _FakeRegistry:
    def __init__(self, capability: _FakeCapability) -> None:
        self._capability = capability

    def list_provider_descriptors(self) -> tuple[object, ...]:
        return ()

    def resolve_provider_capability(self, provider_name: str) -> _FakeCapability | None:
        del provider_name
        return self._capability


class _FakeSettings:
    def __init__(self, stored: ModelSettingsView | None = None) -> None:
        self.patch_calls = 0
        self.stored = stored if stored is not None else ModelSettingsView()
        self.saved: tuple[ModelEntryPatch, ...] = ()

    def read_instance_models(
        self, runtime: InstanceSettingsRuntime
    ) -> ModelSettingsView:
        del runtime
        return self.stored

    async def patch_instance(
        self, runtime: object, patch: object, idempotency_key: object
    ) -> None:
        del runtime, idempotency_key
        self.patch_calls += 1
        assert isinstance(patch, ScopedSettingsPatch)
        self.saved = patch.stated()["models"]


def _service(
    capability: _FakeCapability,
    settings: _FakeSettings | None = None,
    table: ProviderModelPrice | None = None,
) -> ProviderConfigurationService:
    async def read_price(provider: str, model_name: str) -> ProviderModelPrice | None:
        del provider, model_name
        return table

    return ProviderConfigurationService(
        registry=_FakeRegistry(capability),
        settings=cast(object, settings if settings is not None else _FakeSettings()),
        runtime=cast(InstanceSettingsRuntime, object()),
        read_price=read_price,
    )


@pytest.mark.anyio
async def test_set_provider_rejects_api_base_when_capability_lacks_custom_base_url_support() -> (
    None
):
    settings = _FakeSettings()
    service = _service(_FakeCapability(supports_custom_base_url=False), settings)
    request = ProviderSetRequest(
        model_entry=ModelEntryPatch(
            model_id="default",
            protocol="fake-protocol",
            model_name="x",
            api_base="https://example.invalid",
        )
    )

    result = await service.set_provider(_mutation_context(), request)

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)
    assert settings.patch_calls == 0


@pytest.mark.anyio
async def test_set_provider_rejects_stream_false_when_capability_lacks_non_streaming_support() -> (
    None
):
    settings = _FakeSettings()
    service = _service(_FakeCapability(supports_non_streaming=False), settings)
    request = ProviderSetRequest(
        model_entry=ModelEntryPatch(
            model_id="default",
            protocol="fake-protocol",
            model_name="x",
            stream=False,
        )
    )

    result = await service.set_provider(_mutation_context(), request)

    assert isinstance(result, Failure)
    assert isinstance(result.failure(), ValidationBoundaryError)
    assert settings.patch_calls == 0


@pytest.mark.anyio
async def test_set_provider_accepts_its_declared_canonical_base_without_custom_base_support() -> (
    None
):
    settings = _FakeSettings()
    service = _service(
        _FakeCapability(default_base_url="https://provider.example/v1"), settings
    )
    result = await service.set_provider(
        _mutation_context(),
        ProviderSetRequest(
            model_entry=ModelEntryPatch(
                model_id="default",
                protocol="fake-protocol",
                model_name="x",
                api_base="https://provider.example/v1",
            )
        ),
    )
    assert isinstance(result, Success)
    assert settings.patch_calls == 1


@pytest.mark.anyio
async def test_set_provider_accepts_api_base_and_stream_false_when_capability_supports_both() -> (
    None
):
    service = _service(
        _FakeCapability(supports_custom_base_url=True, supports_non_streaming=True)
    )
    request = ProviderSetRequest(
        model_entry=ModelEntryPatch(
            model_id="default",
            protocol="fake-protocol",
            model_name="x",
            api_base="https://example.invalid",
            stream=False,
        )
    )

    result = await service.set_provider(_mutation_context(), request)

    assert result.unwrap().protocol == "fake-protocol"


@pytest.mark.anyio
async def test_setting_a_subscription_explicitly_probes_runtime_auth_off_loop() -> None:
    calls: list[int] = []

    def probe() -> ProviderAuthStatus:
        calls.append(get_ident())
        return ProviderAuthStatus(login_status=ProviderLoginStatus.LOGGED_IN)

    service = _service(
        _FakeCapability(
            credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
            auth_status_provider=probe,
        )
    )
    result = await service.set_provider(
        _mutation_context(),
        ProviderSetRequest(
            model_entry=ModelEntryPatch(
                model_id="default", protocol="fake-protocol", model_name="x"
            )
        ),
    )
    assert isinstance(result, Success)
    assert len(calls) == 1
    assert calls[0] != get_ident()


@pytest.mark.anyio
async def test_setting_a_subscription_does_not_call_an_unread_sign_in_missing() -> None:
    service = _service(
        _FakeCapability(
            credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
            auth_status_provider=lambda: ProviderAuthStatus(
                login_status=ProviderLoginStatus.UNKNOWN
            ),
        )
    )
    result = await service.set_provider(
        _mutation_context(),
        ProviderSetRequest(
            model_entry=ModelEntryPatch(
                model_id="default", protocol="fake-protocol", model_name="x"
            )
        ),
    )
    assert "could not be read" in str(result.failure())


@pytest.mark.anyio
async def test_registering_gpt_6_2_sol_stores_its_codex_subscription_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")
    auth_file = tmp_path / "codex-auth.json"
    auth_file.write_text(
        '{"tokens":{"access_token":"test-token","account_id":"test-account"}}',
        encoding="utf-8",
    )
    instance = tmp_path / "instance"
    async with open_settings_command(config=None, store_root=instance) as services:
        result = await services.provider_configuration.set_provider(
            _mutation_context(),
            ProviderSetRequest(
                model_entry=ModelEntryPatch(
                    model_id="codex-sol",
                    protocol="openai-codex",
                    model_name="gpt-6.2-sol",
                    args={"auth_file": str(auth_file)},
                )
            ),
        )
        assert isinstance(result, Success), result

    async with open_settings_command(config=None, store_root=instance) as services:
        (saved,) = services.settings.read_instance_models(services.runtime).models
        assert saved.model_id == "codex-sol"
        assert saved.input_price_per_1m == 2.0
        assert saved.output_price_per_1m == 10.0


def _subscription() -> _FakeCapability:
    return _FakeCapability(
        credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
        auth_status_provider=lambda: ProviderAuthStatus(
            login_status=ProviderLoginStatus.LOGGED_IN
        ),
    )


async def _connect_subscription(
    table: ProviderModelPrice | None, *, stored: ModelEntryPatch | None = None
) -> ModelEntryPatch:
    settings = _FakeSettings(
        None
        if stored is None
        else ModelSettingsView(
            default_model_id="default",
            models=(
                ModelEntryView(
                    model_id=stored.model_id,
                    model_name=stored.model_name,
                    protocol=stored.protocol,
                    input_price_per_1m=stored.input_price_per_1m,
                    output_price_per_1m=stored.output_price_per_1m,
                ),
            ),
        )
    )
    result = await _service(_subscription(), settings, table).set_provider(
        _mutation_context(),
        ProviderSetRequest(
            model_entry=ModelEntryPatch(
                model_id="default", protocol="fake-protocol", model_name="x"
            )
        ),
    )
    assert isinstance(result, Success)
    (saved,) = settings.saved
    return saved


@pytest.mark.anyio
async def test_connecting_a_table_known_subscription_model_stores_the_table_price() -> (
    None
):
    saved = await _connect_subscription(
        ProviderModelPrice(input_per_1m=3.0, output_per_1m=15.0)
    )
    assert (saved.input_price_per_1m, saved.output_price_per_1m) == (3.0, 15.0)


@pytest.mark.anyio
async def test_connecting_a_table_unknown_subscription_model_stores_no_price() -> None:
    saved = await _connect_subscription(None)
    assert (saved.input_price_per_1m, saved.output_price_per_1m) == (0.0, 0.0)


@pytest.mark.anyio
async def test_connecting_keeps_a_price_the_person_already_stored() -> None:
    saved = await _connect_subscription(
        ProviderModelPrice(input_per_1m=3.0, output_per_1m=15.0),
        stored=ModelEntryPatch(
            model_id="default",
            protocol="fake-protocol",
            model_name="x",
            input_price_per_1m=1.0,
            output_price_per_1m=2.0,
        ),
    )
    assert (saved.input_price_per_1m, saved.output_price_per_1m) == (1.0, 2.0)
