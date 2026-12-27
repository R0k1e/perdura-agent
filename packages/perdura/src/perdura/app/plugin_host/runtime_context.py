"""Capabilities handed to a demanded Plugin runtime factory."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from perdura.abi.plugin.context import PluginSecretService, PluginShellRuntime
from perdura.abi.plugin.gateway import GatewaySpecSource
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.implementation import PluginImplementationResolver
from perdura.abi.plugin.mcp_oauth import McpSignIn
from perdura.abi.plugin.ownership import PluginInstanceKey
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.kernel.agent.llm_registry import LLMRegistryPort


@runtime_checkable
class SecretReadsPort(Protocol):
    def secret_reads(self) -> tuple[Callable[[], object], ...]: ...


@dataclass(frozen=True)
class PluginRuntimeContext:
    plugin_name: str
    instance_key: PluginInstanceKey | None
    implementations: PluginImplementationResolver
    gateway_specs: GatewaySpecSource
    withdrawn_tool_modules: frozenset[str] = frozenset()
    secret_service: PluginSecretService | None = None
    egress_factory: HostConfiguredEgressFactory | None = None
    shell_service: PluginShellRuntime | None = None
    secret_resolvers: ContextSecretResolverFactory | None = None
    llm_registry: LLMRegistryPort | None = None
    mcp_sign_in: McpSignIn | None = None
    # The ways to the secret store that the code of this package has taken.
    _taken: list[SecretReadsPort] = field(default_factory=list, repr=False)

    def host_plugin_registry(self) -> GatewaySpecSource:
        return self.gateway_specs

    @property
    def secrets(self) -> PluginSecretService:
        if self.secret_service is None:
            raise RuntimeError("Plugin runtime secret service is unavailable")
        self._take(self.secret_service)
        return self.secret_service

    @property
    def context_secret_resolver_factory(self) -> ContextSecretResolverFactory | None:
        self._take(self.secret_resolvers)
        return self.secret_resolvers

    def _take(self, source: object) -> None:
        if isinstance(source, SecretReadsPort) and all(
            source is not taken for taken in self._taken
        ):
            self._taken.append(source)

    def secret_reads(self) -> tuple[Callable[[], object], ...]:
        """A read of each value the code of this package may ask for by now.

        A package that never took a way to the store is not kept waiting for it.
        """

        return tuple(read for source in self._taken for read in source.secret_reads())

    @property
    def egress(self) -> HostConfiguredEgressFactory:
        if self.egress_factory is None:
            raise RuntimeError("Plugin runtime egress factory is unavailable")
        return self.egress_factory

    @property
    def shell_runtime(self) -> PluginShellRuntime:
        if self.shell_service is None:
            raise RuntimeError("Plugin shell runtime is unavailable")
        return self.shell_service
