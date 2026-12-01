from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.json import JsonValue
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.contracts.config.sections.secrets import SecretLocatorView
from perdura.contracts.dashboard.scopes import ConfigValueSource
from pydantic import BaseModel, ConfigDict


class ScopedSecretFieldState(BaseModel):
    model_config = ConfigDict(frozen=True)

    local_locators: tuple[SecretLocatorView, ...] = ()
    effective_locators: tuple[SecretLocatorView, ...] = ()
    inherited_from: ConfigValueSource = ConfigValueSource.BUILTIN
    metadata: JsonValue | None = None


def build_instance_secret_field_state(
    secret_values: Mapping[str, str],
) -> ScopedSecretFieldState:
    locators = _locator_tuple(secret_values, ConfigValueSource.INSTANCE)
    return ScopedSecretFieldState(
        local_locators=locators,
        effective_locators=locators,
        inherited_from=_summarize_sources(locators),
        metadata=_build_effective_sources_metadata(locators),
    )


def _locator_tuple(
    secret_values: Mapping[str, str],
    source: ConfigValueSource,
) -> tuple[SecretLocatorView, ...]:
    return tuple(
        SecretLocatorView(
            key=name,
            configured=bool(value),
            source=source,
            local_decision=SecretLocalDecision.BIND,
            effective_source=source,
        )
        for name, value in sorted(secret_values.items())
    )


def _build_effective_sources_metadata(
    locators: tuple[SecretLocatorView, ...],
) -> JsonValue:
    return {
        "effective_sources": [
            {"key": locator.key, "source": locator.source.value} for locator in locators
        ]
    }


def _summarize_sources(
    locators: tuple[SecretLocatorView, ...],
) -> ConfigValueSource:
    sources = {locator.source for locator in locators}
    if not sources:
        return ConfigValueSource.BUILTIN
    if sources == {ConfigValueSource.INSTANCE}:
        return ConfigValueSource.INSTANCE
    if sources == {ConfigValueSource.CONTEXT}:
        return ConfigValueSource.CONTEXT
    raise ValueError("A secret projection cannot mix Instance and Context owners")


__all__ = [
    "ScopedSecretFieldState",
    "build_instance_secret_field_state",
]
