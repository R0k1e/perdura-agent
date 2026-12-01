from __future__ import annotations

from perdura.abi.context import ContextRevision
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.contracts.dashboard.scopes import ConfigValueSource
from pydantic import BaseModel, ConfigDict


class SecretLocatorView(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str
    origin: ContextRevision | None = None
    configured: bool
    source: ConfigValueSource
    local_decision: SecretLocalDecision = SecretLocalDecision.INHERIT
    effective_source: ConfigValueSource | None = None


class SecretsSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True)

    locators: tuple[SecretLocatorView, ...] = ()


def read_secrets_settings(secrets: dict[str, str]) -> SecretsSettingsView:
    locators = [
        SecretLocatorView(
            key=key,
            configured=bool(value),
            source=ConfigValueSource.INSTANCE,
        )
        for key, value in sorted(secrets.items())
    ]
    return SecretsSettingsView(locators=tuple(locators))
