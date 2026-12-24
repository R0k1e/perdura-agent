from __future__ import annotations

from perdura.app.config.sections.execution import ExecutionSettingsPatch
from perdura.contracts.config.models import ModelEntryPatch
from perdura.kernel.instance.settings_models import InstanceSettingsPatch
from perdura.primitive.identities import normalized_model_id
from pydantic import BaseModel, ConfigDict, field_validator


class ScopedProfileSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_timezone: str | None = None


class ScopedModelsSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    default_model_id: str | None = None
    models: tuple[ModelEntryPatch, ...] | None = None

    @field_validator("default_model_id")
    @classmethod
    def _normalize_default_model_id(cls, value: str | None) -> str | None:
        return normalized_model_id(value)


class ScopedNotificationSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    interaction_popup_enabled: bool | None = None
    interaction_sound_enabled: bool | None = None


class ScopedDiagnosticsSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trace_enabled: bool | None = None
    retention_max_diagnostics: int | None = None
    evaluation_preset: bool | None = None


class ScopedSettingsPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    profile: ScopedProfileSettingsPatch | None = None
    models: ScopedModelsSettingsPatch | None = None
    execution: ExecutionSettingsPatch | None = None
    notifications: ScopedNotificationSettingsPatch | None = None
    diagnostics: ScopedDiagnosticsSettingsPatch | None = None


def _settings_plane_sections() -> dict[str, str]:
    """Which section of the scoped patch carries each Instance settings field."""

    sections: dict[str, str] = {}
    for section_name, section_type in (
        ("profile", ScopedProfileSettingsPatch),
        ("models", ScopedModelsSettingsPatch),
        ("execution", ExecutionSettingsPatch),
        ("notifications", ScopedNotificationSettingsPatch),
        ("diagnostics", ScopedDiagnosticsSettingsPatch),
    ):
        for field_name in section_type.model_fields:
            if field_name in InstanceSettingsPatch.model_fields:
                sections[field_name] = section_name
    return sections


_SECTION_OF_INSTANCE_FIELD = _settings_plane_sections()

INSTANCE_SETTINGS_PLANE_FIELDS: frozenset[str] = frozenset(_SECTION_OF_INSTANCE_FIELD)
"""The Instance settings fields one settings patch can state."""

# A model declaration is submitted in the settings plane's own shape, which
# carries its credential inline until it is bound; the Instance patch holds the
# bound form.
_SUBMITTED_IN_PLANE_SHAPE = frozenset({"models"})


def instance_settings_scoped_patch_from_fields(
    payload: dict[str, object],
) -> ScopedSettingsPatch:
    """Build the one Instance settings patch `payload` names, field by field.

    `InstanceSettingsPatch`'s own model validator -- Field bounds, and the
    non-empty-change rule -- is the sole authority: this raises `ValueError`
    exactly when that existing validator would refuse `payload`, and no
    bound, default, or emptiness check is duplicated here. A caller such as
    `perdura.cli.commands.settings` that cannot import
    `perdura.kernel.instance.settings_models` directly reuses that
    validator through this `perdura.app`-layer function instead. Each field is
    placed in the section of the scoped patch that carries it, so the patch is
    submitted through `SettingsUseCases.dashboard_patch_instance`
    exactly as the Dashboard submits one.
    """

    unknown = sorted(set(payload) - INSTANCE_SETTINGS_PLANE_FIELDS)
    if unknown:
        raise ValueError(
            "instance_settings_scoped_patch_from_fields: not a field the "
            f"Instance settings plane writes; fields={unknown!r}"
        )
    bounded = {
        name: value
        for name, value in payload.items()
        if name not in _SUBMITTED_IN_PLANE_SHAPE
    }
    if bounded or not payload:
        InstanceSettingsPatch.model_validate(bounded)
    sections: dict[str, dict[str, object]] = {}
    for name, value in payload.items():
        sections.setdefault(_SECTION_OF_INSTANCE_FIELD[name], {})[name] = value
    return ScopedSettingsPatch.model_validate(sections)


__all__ = [
    "ScopedModelsSettingsPatch",
    "ScopedNotificationSettingsPatch",
    "ScopedProfileSettingsPatch",
    "ScopedSettingsPatch",
    "instance_settings_scoped_patch_from_fields",
]
