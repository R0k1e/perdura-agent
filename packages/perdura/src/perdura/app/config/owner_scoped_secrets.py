from __future__ import annotations

from collections.abc import Iterable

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


def build_instance_secret_field_state(names: Iterable[str]) -> ScopedSecretFieldState:
    """State the bound names; a stored value is not read to say that it is there."""

    locators = _locator_tuple(names, ConfigValueSource.INSTANCE)
    return ScopedSecretFieldState(
        local_locators=locators,
        effective_locators=locators,
        inherited_from=_summarize_sources(locators),
        metadata=_build_effective_sources_metadata(locators),
    )


def _locator_tuple(
    names: Iterable[str],
    source: ConfigValueSource,
) -> tuple[SecretLocatorView, ...]:
    return tuple(
        SecretLocatorView(
            key=name,
            configured=True,
            source=source,
            local_decision=SecretLocalDecision.BIND,
            effective_source=source,
        )
        for name in sorted(names)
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
