"""Settings values from one resolved Context and the shared Instance inventory.

The execution values and origins come from the resolved Context. Other fields
come from the shared Instance inventory; model credentials are never disclosed.
"""

from __future__ import annotations

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.settings_fields import SETTINGS_FIELDS, SettingReading
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from pydantic import BaseModel, JsonValue, TypeAdapter

_JSON_VALUE = TypeAdapter(JsonValue)
_EXECUTION_FIELDS = frozenset(ExecutionSettings.model_fields)
_INSTANCE_FIELDS = frozenset(field.value for field in InstanceSettingField)
_DECLARED = frozenset(field.name for field in SETTINGS_FIELDS)

if _DECLARED != _EXECUTION_FIELDS | _INSTANCE_FIELDS:
    raise ValueError(
        "settings_reading.py: every settings field is declared once in "
        "SETTINGS_FIELDS and every declaration is a field the state holds; "
        f"undeclared={sorted((_EXECUTION_FIELDS | _INSTANCE_FIELDS) - _DECLARED)!r} "
        f"unknown={sorted(_DECLARED - _EXECUTION_FIELDS - _INSTANCE_FIELDS)!r}"
    )


def _instance_value(state: InstanceSettingsState, name: str) -> JsonValue:
    if name == InstanceSettingField.MODELS.value:
        # Ids only: a model's endpoint, credential reference and provider
        # arguments are operator configuration no read returns.
        return [model.model_id for model in state.models]
    value = getattr(state, name)
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return _JSON_VALUE.dump_python(value, mode="json")


def read_context_settings(
    *, instance: InstanceSettingsState, configuration: ResolvedContext
) -> dict[str, SettingReading]:
    """Read the existing settings inventory with exact Context provenance."""
    execution = configuration.settings.model_dump(mode="json")
    readings: dict[str, SettingReading] = {}
    for field in SETTINGS_FIELDS:
        if field.name in _EXECUTION_FIELDS:
            origin = configuration.origin_for(field.name)
            readings[field.name] = SettingReading(
                value=execution[field.name],
                scope=configuration.scope_for(field.name),
                origin=origin,
            )
        else:
            readings[field.name] = SettingReading(
                value=_instance_value(instance, field.name),
                scope=OwnerScopeKind.INSTANCE
                if InstanceSettingField(field.name) in instance.explicit_fields
                else None,
                origin=None,
            )
    return readings


__all__ = ["read_context_settings"]
