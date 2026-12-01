from __future__ import annotations

from pathlib import Path

from helpers.config_service import build_test_config_service
from helpers.published_instance_settings import published_instance_settings
from helpers.runtime_registries import (
    build_test_provider_registry,
    probe_builtin_plugin_registry,
)
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.app.config.service import ConfigService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.config.account_usage import (
    AccountUsageFetchResult,
    AccountUsageSnapshot,
    AccountUsageWindow,
)
from perdura.infra.runtime.config.account_usage_read_model import read_account_usage
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings_models import (
    InstanceModelSettings,
    InstanceSettingsPatch,
    InstanceSettingsState,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import OccurredAt


class _Runtime:
    def __init__(self, settings: InstanceSettingsState) -> None:
        self.state = InstanceState(settings=settings)

    def command_time(self) -> OccurredAt:
        return OccurredAt(1.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        raise RuntimeError(f"_Runtime.submit_instance: unexpected command={command!r}")


def _settings(tmp_path: Path, config: ConfigService) -> SettingsUseCases:
    return SettingsUseCases(
        SecretOperationBackend(
            tmp_path / "operations.json",
            LocalSecretBackend(tmp_path / "secrets.json"),
        ),
        config,
    )


async def _fake_account_usage_result(
    provider: str | None,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    auth_file: str | None = None,
    plugin_registry: object | None = None,
) -> AccountUsageFetchResult:
    del base_url, api_key, auth_file, plugin_registry
    return AccountUsageFetchResult(
        snapshot=AccountUsageSnapshot(
            provider=provider or "",
            source="usage_api",
            fetched_at=1_900_000_000.0,
            title="Account limits",
            plan="Pro",
            windows=(
                AccountUsageWindow(
                    label="Session",
                    used_percent=25.0,
                    reset_at=1_900_003_600.0,
                ),
            ),
            details=("Credits balance: $8.00",),
        )
    )


async def test_read_account_usage_uses_default_model_and_renders_snapshot(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    runtime = _Runtime(
        published_instance_settings(
            InstanceSettingsPatch(
                default_model_id="codex",
                models=(
                    InstanceModelSettings(
                        model_id="codex",
                        model_name="codex",
                        protocol="openai-codex",
                        api_base="https://chatgpt.com/backend-api/codex",
                    ),
                ),
            )
        )
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.config.account_usage_read_model.fetch_account_usage_result",
        _fake_account_usage_result,
    )
    monkeypatch.setattr(
        "perdura.infra.runtime.config.account_usage_read_model.render_account_usage_lines",
        lambda snapshot, markdown=False: [
            snapshot.title,
            f"Provider: {snapshot.provider}",
            *snapshot.details,
        ],
    )
    plugin_registry = probe_builtin_plugin_registry(frozenset({PluginSurface.CONFIG}))
    plugin_registry.provider_registry = build_test_provider_registry()

    config = build_test_config_service(tmp_path, plugin_registry=plugin_registry)
    settings = _settings(tmp_path, config)
    view = await read_account_usage(
        config,
        runtime,
        settings,
    )

    assert view.model_name == "codex"
    assert view.provider == "openai-codex"
    assert view.supported is True
    assert view.access_mode.value == "local_subscription"
    assert view.access_ready is True
    assert view.plan == "Pro"
    assert view.lines == (
        "Account limits",
        "Provider: openai-codex",
        "Credits balance: $8.00",
    )
    # The structured field is carried forward from the snapshot directly,
    # not re-derived from the rendered `lines` prose above.
    assert view.windows == (
        AccountUsageWindow(
            label="Session",
            used_percent=25.0,
            reset_at=1_900_003_600.0,
        ),
    )


async def test_read_account_usage_refuses_malformed_selected_auth_file(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    runtime = _Runtime(
        published_instance_settings(
            InstanceSettingsPatch(
                default_model_id="codex",
                models=(
                    InstanceModelSettings(
                        model_id="codex",
                        model_name="codex",
                        protocol="openai-codex",
                        args={"auth_file": 42},
                    ),
                ),
            )
        )
    )
    plugin_registry = probe_builtin_plugin_registry(frozenset({PluginSurface.CONFIG}))
    plugin_registry.provider_registry = build_test_provider_registry()
    config = build_test_config_service(tmp_path, plugin_registry=plugin_registry)
    view = await read_account_usage(config, runtime, _settings(tmp_path, config))
    assert view.access_ready is False
    assert view.error is not None
    assert view.windows == ()
