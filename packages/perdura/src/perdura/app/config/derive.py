"""Projection of bootstrap wiring plus Message-owned settings into one config.

Section read/merge helpers used to live here for writing settings back into a
config dict. Settings are Messages now, so nothing writes a config dict and the
helpers had no callers left.
"""

from __future__ import annotations

from perdura.abi.plugin.provider import ProviderModelMetadata
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.config.final_bootstrap import (
    FinalBootstrapConfig,
    project_runtime_wiring_config,
)
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelEntryView,
    ModelSettingsView,
)
from perdura.kernel.execution.profile_config import ModelConfig, RetryConfig
from perdura.kernel.instance.settings_models import (
    InstanceModelSettings,
    InstanceSettingsState,
)
from perdura.primitive.identities import ModelId, SecretName
from perdura.primitive.secrets import EnvRef


def project_model_settings_view(
    settings: InstanceSettingsState,
) -> ModelSettingsView:
    """Project redacted configured models from canonical Instance settings."""

    return ModelSettingsView(
        default_model_id=ModelId(settings.default_model_id),
        models=tuple(
            ModelEntryView.model_validate(
                {
                    **model.model_dump(mode="python"),
                    "api_base": model.api_base or "",
                    "api_key_ref": model.api_key_ref or "",
                }
            )
            for model in settings.models
        ),
    )


def project_configured_model_prices(
    settings: InstanceSettingsState,
) -> dict[str, ProviderModelMetadata]:
    """Capture current prices by model ID without resolving credentials."""
    return {
        model.model_id: ProviderModelMetadata(
            model_name=model.model_name,
            provider=model.protocol,
            input_price_per_1m=model.input_price_per_1m,
            output_price_per_1m=model.output_price_per_1m,
        )
        for model in settings.models
    }


def project_inference_config(
    *,
    bootstrap: FinalBootstrapConfig,
    settings: InstanceSettingsState,
) -> ExperimentConfig:
    """Project reference-only runtime configuration from Instance settings."""

    static = project_runtime_wiring_config(bootstrap)
    models = {
        model.model_id: project_instance_model(model) for model in settings.models
    }
    payload = static.model_dump(mode="python")
    payload.update(
        {
            "default_model_id": settings.default_model_id,
            "seed": settings.seed,
            "temperature": settings.temperature,
            "models": models,
            "context_budget_measured_factor": settings.context_budget_measured_factor,
            "context_budget_estimated_factor": settings.context_budget_estimated_factor,
            "code_context_keep_steps": settings.code_context_keep_steps,
            "observation_window": settings.observation_window,
            "observation_window_ceiling": settings.observation_window_ceiling,
            "user_timezone": settings.user_timezone,
            "retry": RetryConfig.model_validate(
                settings.retry.model_dump(mode="python")
            ),
        }
    )
    return ExperimentConfig.model_validate(payload)


def project_instance_model(model: InstanceModelSettings) -> ModelConfig:
    """Project one committed instance model into the runtime model contract."""
    return ModelConfig.model_validate(
        {
            **model.model_dump(mode="python"),
            "provider": model.protocol,
            "api_key": None
            if model.api_key_ref is None
            else EnvRef(env_name=SecretName(str(model.api_key_ref))),
        }
    )


def instance_model_settings(
    model: ModelEntryPatch, *, api_key_ref: str | None
) -> InstanceModelSettings:
    """The stored definition a submitted model entry states."""
    return InstanceModelSettings.model_validate(
        {
            **model.model_dump(mode="python"),
            "api_base": model.api_base or None,
            "api_key_ref": api_key_ref,
        }
    )


def project_model_entry(
    model: ModelEntryPatch,
    *,
    api_key_ref: str | None = None,
) -> ModelConfig:
    """Project a model draft through the same runtime model-field authority."""
    return project_instance_model(
        instance_model_settings(
            model, api_key_ref=api_key_ref or model.api_key_ref or None
        )
    )
