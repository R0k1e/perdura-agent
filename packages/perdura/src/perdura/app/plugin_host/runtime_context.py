"""Capabilities handed to a demanded Plugin runtime factory."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.plugin.context import PluginSecretService, PluginShellRuntime
from perdura.abi.plugin.gateway import GatewaySpecSource
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.implementation import PluginImplementationResolver
from perdura.abi.plugin.mcp_oauth import McpSignIn
from perdura.abi.plugin.ownership import PluginInstanceKey
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.kernel.agent.llm_registry import LLMRegistryPort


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
    context_secret_resolver_factory: ContextSecretResolverFactory | None = None
    llm_registry: LLMRegistryPort | None = None
    mcp_sign_in: McpSignIn | None = None

    def host_plugin_registry(self) -> GatewaySpecSource:
        return self.gateway_specs

    @property
    def secrets(self) -> PluginSecretService:
        if self.secret_service is None:
            raise RuntimeError("Plugin runtime secret service is unavailable")
        return self.secret_service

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
