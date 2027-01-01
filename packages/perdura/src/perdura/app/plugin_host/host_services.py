"""Host service adapters exposed through PluginContext."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from typing import Protocol

from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.secret_reads import released_read


class SecretReadServicePort(Protocol):
    def resolve_secret_value(self, name: str | None) -> str | None: ...

    def secret_configured(self, name: str) -> bool: ...

    def read_secret_bindings(self) -> Mapping[str, SecretBindingMetadata]: ...


class SetupPluginSecretService:
    """Read plugin configuration from setup-managed secrets and env."""

    def __init__(
        self,
        service: SecretReadServicePort,
    ) -> None:
        self._service = service

    def read(self, name: str) -> str:
        value = released_read(partial(self._service.resolve_secret_value, name))
        if value is not None:
            return value
        raise KeyError(
            f"SetupPluginSecretService.read: secret {name!r} is not configured"
        )

    def secret_reads(self) -> tuple[Callable[[], object], ...]:
        """A read of each value that ``read`` may be asked for."""

        return tuple(
            partial(self._service.resolve_secret_value, name)
            for name in self._service.read_secret_bindings()
        )

    def configured(self, name: str) -> bool:
        return self._service.secret_configured(name)


__all__ = ["SetupPluginSecretService"]
