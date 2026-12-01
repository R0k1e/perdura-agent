"""Host service adapters exposed through PluginContext."""

from __future__ import annotations

from typing import Protocol


class SecretReadServicePort(Protocol):
    def resolve_secret_value(self, name: str | None) -> str | None: ...

    def secret_configured(self, name: str) -> bool: ...


class SetupPluginSecretService:
    """Read plugin configuration from setup-managed secrets and env."""

    def __init__(
        self,
        service: SecretReadServicePort,
    ) -> None:
        self._service = service

    def read(self, name: str) -> str:
        value = self._service.resolve_secret_value(name)
        if value is not None:
            return value
        raise KeyError(
            f"SetupPluginSecretService.read: secret {name!r} is not configured"
        )

    def configured(self, name: str) -> bool:
        return self._service.secret_configured(name)


__all__ = ["SetupPluginSecretService"]
