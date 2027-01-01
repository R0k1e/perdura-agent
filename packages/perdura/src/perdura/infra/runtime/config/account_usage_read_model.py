from __future__ import annotations

from functools import partial

from perdura.app.config.service import ConfigService
from perdura.app.secret_reads import with_secrets
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.infra.runtime.config.account_usage import (
    AccountUsageAccessMode,
    AccountUsageGovernor,
    AccountUsageSettingsView,
    account_usage_cache_key,
    fetch_account_usage_result,
    render_account_usage_lines,
)


def _provider_capability(config_service: ConfigService, provider: str):
    return config_service.require_plugin_registry().resolve_provider_capability(
        provider
    )


def _normalized_model_name(value: str | None) -> str:
    return value.strip() if isinstance(value, str) else ""


async def read_account_usage(
    config_service: ConfigService,
    runtime: InstanceSettingsRuntime,
    settings: SettingsUseCases,
    governor: AccountUsageGovernor | None = None,
) -> AccountUsageSettingsView:
    model_settings = settings.read_instance_models(runtime)
    default_model_id = _normalized_model_name(model_settings.default_model_id)
    if not default_model_id:
        return AccountUsageSettingsView(
            access_ready=False,
            error="Set a default model before loading account usage.",
        )

    default_model = next(
        (
            model
            for model in model_settings.models
            if model.model_id.strip() == default_model_id
        ),
        None,
    )
    if default_model is None:
        return AccountUsageSettingsView(
            model_name=default_model_id,
            access_ready=False,
            error="The configured default model is not present in the model registry.",
        )

    provider = default_model.protocol.strip().lower() or None
    base_url = default_model.api_base.strip() or None
    if provider is None:
        return AccountUsageSettingsView(
            model_name=default_model.model_name,
            access_ready=False,
            error="Configure a provider for the default model before loading account usage.",
        )

    capability = _provider_capability(config_service, provider)
    if capability is None or not capability.supports_account_usage:
        return AccountUsageSettingsView(
            model_name=default_model.model_name,
            provider=provider,
            base_url=base_url,
            supported=False,
            access_mode=AccountUsageAccessMode.NONE,
            access_ready=False,
            error=None,
        )

    api_key: str | None = None
    if capability.account_usage_access_mode is AccountUsageAccessMode.API_KEY:
        api_key = await with_secrets(
            partial(
                settings.resolve_instance_secret, runtime, default_model.api_key_ref
            )
        )
    if (
        capability.account_usage_access_mode is AccountUsageAccessMode.API_KEY
        and api_key is None
    ):
        return AccountUsageSettingsView(
            model_name=default_model.model_name,
            provider=provider,
            base_url=base_url,
            supported=True,
            access_mode=AccountUsageAccessMode.API_KEY,
            access_ready=False,
            error="Configure the default model API key before loading account usage.",
        )

    configured_auth_file = default_model.args.get("auth_file")
    if configured_auth_file is not None and not isinstance(configured_auth_file, str):
        return AccountUsageSettingsView(
            model_name=default_model.model_name,
            provider=provider,
            base_url=base_url,
            supported=True,
            access_mode=capability.account_usage_access_mode,
            access_ready=False,
            error="Default model args.auth_file must be a string.",
        )

    async def fetch():
        return await fetch_account_usage_result(
            provider,
            base_url=base_url,
            api_key=api_key,
            auth_file=configured_auth_file or None,
            plugin_registry=_require_plugin_registry(config_service),
        )

    if governor is None:
        result = await fetch()
    else:
        result = await governor.read(
            account_usage_cache_key(
                provider,
                base_url=base_url,
                api_key=api_key,
                auth_file=configured_auth_file or None,
            ),
            fetch,
        )

    snapshot = result.snapshot
    if snapshot is None and result.error is not None:
        return AccountUsageSettingsView(
            model_name=default_model.model_name,
            provider=provider,
            base_url=base_url,
            supported=True,
            access_mode=capability.account_usage_access_mode,
            access_ready=True,
            error=result.error,
            error_code=result.error_code,
        )
    if snapshot is None:
        return AccountUsageSettingsView(
            model_name=default_model.model_name,
            provider=provider,
            base_url=base_url,
            supported=True,
            access_mode=capability.account_usage_access_mode,
            access_ready=True,
            error="Account usage is unavailable for the current provider configuration.",
        )

    return AccountUsageSettingsView(
        model_name=default_model.model_name,
        provider=provider,
        base_url=base_url,
        supported=True,
        access_mode=capability.account_usage_access_mode,
        access_ready=True,
        title=snapshot.title,
        plan=snapshot.plan,
        lines=tuple(render_account_usage_lines(snapshot, markdown=False)),
        windows=snapshot.windows,
        error=result.error,
        error_code=result.error_code,
        fetched_at=snapshot.fetched_at,
    )


def _require_plugin_registry(config_service: ConfigService):
    return config_service.require_plugin_registry()


__all__ = [
    "AccountUsageSettingsView",
    "read_account_usage",
]
