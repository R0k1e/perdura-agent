"""The operator's settings patch, derived from the settings declaration.

A patch keeps three states per field apart: a field it does not name is left
alone, a value sets the field, and None gives up the scope's ownership of it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Self

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.settings_fields import OPERATOR_FIELDS
from perdura.contracts.config.models import ModelEntryPatch
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.instance.settings_models import InstanceSettingsPatch
from perdura.primitive.identities import normalized_model_id
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    model_validator,
)

# A model declaration is submitted with its credential inline until it is bound;
# the Instance patch holds the bound form.
_SUBMITTED_TYPES: Mapping[str, object] = {
    "default_model_id": Annotated[str | None, AfterValidator(normalized_model_id)],
    "models": tuple[ModelEntryPatch, ...] | None,
    "retry": RetryConfig | None,
}

_SECTION_OF_FIELD: Mapping[str, str] = {
    field.name: field.group.section
    for field in OPERATOR_FIELDS
    if field.group is not None
}

INSTANCE_SETTINGS_PLANE_FIELDS: frozenset[str] = frozenset(_SECTION_OF_FIELD)
"""The Instance settings fields one settings patch can state."""


class _SettingsSection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _DeclaredSection(_SettingsSection):
    """A patch section whose fields are the settings declared for it."""

    def __init_subclass__(cls, *, section: str) -> None:
        super().__init_subclass__()
        cls.__annotations__ = {
            name: _SUBMITTED_TYPES.get(
                name, InstanceSettingsPatch.model_fields[name].annotation
            )
            for name, owner in _SECTION_OF_FIELD.items()
            if owner == section
        }
        for name in cls.__annotations__:
            setattr(cls, name, None)


class ScopedProfileSettingsPatch(_DeclaredSection, section="profile"): ...


class ScopedModelsSettingsPatch(_DeclaredSection, section="models"): ...


class ScopedNotificationSettingsPatch(_DeclaredSection, section="notifications"): ...


class ScopedDiagnosticsSettingsPatch(_DeclaredSection, section="diagnostics"): ...


class ExecutionSettingsPatch(_DeclaredSection, section="execution"):
    @model_validator(mode="before")
    @classmethod
    def _reject_removed_keys(cls, value: object) -> object:
        """SETTINGS-MIGRATION-001: name the replacement settings instead of
        letting a stale client's key surface as an opaque 'extra field'
        rejection."""
        if isinstance(value, dict) and "code_context_limit" in value:
            raise ValueError(
                "execution.code_context_limit was removed; set "
                "context_budget_measured_factor and context_budget_estimated_factor "
                "instead"
            )
        if isinstance(value, dict) and "replay_retained_calls" in value:
            raise ValueError(
                "execution.replay_retained_calls was removed; new Steps always "
                "replay retained execute_python calls"
            )
        return value


class ScopedSettingsPatch(_SettingsSection):
    profile: ScopedProfileSettingsPatch | None = None
    models: ScopedModelsSettingsPatch | None = None
    execution: ExecutionSettingsPatch | None = None
    notifications: ScopedNotificationSettingsPatch | None = None
    diagnostics: ScopedDiagnosticsSettingsPatch | None = None
    revoke_always_allow: tuple[AlwaysAllowEntry, ...] = ()
    """Single entries to remove, whatever else the list holds by then."""

    @classmethod
    def of(cls, stated: Mapping[str, object]) -> Self:
        """The patch that states these fields, each in the section that carries it."""

        sections: dict[str, dict[str, object]] = {}
        for name, value in stated.items():
            sections.setdefault(_SECTION_OF_FIELD[name], {})[name] = value
        return cls.model_validate(sections)

    def stated(self) -> dict[str, object]:
        """Every field the patch names, whatever section carries it."""

        return {
            name: getattr(section, name)
            for section in (
                self.profile,
                self.models,
                self.execution,
                self.notifications,
                self.diagnostics,
            )
            if section is not None
            for name in section.model_fields_set
        }


def instance_settings_scoped_patch_from_fields(
    payload: dict[str, object],
) -> ScopedSettingsPatch:
    """Build the one Instance settings patch `payload` names, field by field.

    `InstanceSettingsPatch`'s own validation -- Field bounds, and the
    non-empty-change rule -- is the sole authority: this raises `ValueError`
    exactly when it would refuse `payload`.
    """

    unknown = sorted(set(payload) - INSTANCE_SETTINGS_PLANE_FIELDS)
    if unknown:
        raise ValueError(
            "instance_settings_scoped_patch_from_fields: not a field the "
            f"Instance settings plane writes; fields={unknown!r}"
        )
    bounded = {name: value for name, value in payload.items() if name != "models"}
    if bounded or not payload:
        InstanceSettingsPatch.model_validate(bounded)
    return ScopedSettingsPatch.of(payload)


__all__ = [
    "INSTANCE_SETTINGS_PLANE_FIELDS",
    "ScopedSettingsPatch",
    "instance_settings_scoped_patch_from_fields",
]
