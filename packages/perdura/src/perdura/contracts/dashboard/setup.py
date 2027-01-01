"""Immutable setup payload authority for the Dashboard boundary."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.plugin.provider import (
    ProviderCredentialMode,
    ProviderErrorCode,
)
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelSettingsPatch,
    ModelSettingsView,
)
from perdura.contracts.dashboard.model_failure import DashboardModelFailureView
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel, ConfigDict


class DashboardSetupConfigView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    models: ModelSettingsView | None = None


class DashboardSetupStatusView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: SetupPhase


def dashboard_setup_config_view(config: SetupConfigView) -> DashboardSetupConfigView:
    return DashboardSetupConfigView(models=config.models)


class SetupConfigPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    models: ModelSettingsPatch | None = None


class SetupConfigView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    models: ModelSettingsView | None = None


class ProviderTestRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    model_entry: ModelEntryPatch
    auth_mode: ProviderCredentialMode | None = None


@unique
class ProviderTestRefusal(StrEnum):
    """Why a model test was refused before any provider was called."""

    PROVIDER_REQUIRED = "provider_required"
    MODEL_REQUIRED = "model_required"
    AUTH_MODE_UNSUPPORTED = "auth_mode_unsupported"
    API_BASE_UNSUPPORTED = "api_base_unsupported"
    API_KEY_REQUIRED = "api_key_required"  # pragma: allowlist secret
    DEFAULT_MODEL_MISSING = "default_model_missing"
    DEFAULT_MODEL_INCOMPLETE = "default_model_incomplete"


class ProviderTestResponse(BaseModel):
    """One model test's outcome.

    What a person reads comes from typed fields the Dashboard words in the
    reader's language: ``refusal`` for a test refused before any provider was
    called, ``error_code`` for a provider failure, and ``credential_mode`` for
    which next step fits it. ``message`` is the diagnostic statement in
    English, for the CLI's JSON and the technical details.
    """

    model_config = ConfigDict(frozen=True)

    ok: bool
    protocol: str
    model: str
    message: str
    output: str | None = None
    refusal: ProviderTestRefusal | None = None
    error_code: ProviderErrorCode | None = None
    credential_mode: ProviderCredentialMode | None = None
    # What the provider answered and the address called, present only when the
    # test reached a provider; every credential in it is masked.
    model_failure: DashboardModelFailureView | None = None
    # The address a passed test called; ``model_failure`` states a failed one's.
    request_url: str | None = None


class SetupCompletionRequest(BaseModel):
    """What a setup completion verifies.

    Without ``models`` it verifies the saved default model. With them, as a
    connect sends them, it tests their default once and saves them only if
    that test passes, then completes.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    models: ModelSettingsPatch | None = None


class SetupCompletionView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    completed: bool
    phase: SetupPhase
    message: str
    # The model test that refused completion, when one ran and failed.
    model_test: ProviderTestResponse | None = None
