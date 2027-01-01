"""Pinned Plugin registration composition without runtime backing injection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.plugin.context import PluginShellRuntime
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.mcp_oauth import McpSignIn
from perdura.abi.plugin.ownership import PluginInstanceKey
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.host_services import (
    SecretReadServicePort,
    SetupPluginSecretService,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry

if TYPE_CHECKING:
    from perdura.kernel.agent.llm_registry import LLMRegistryPort


@dataclass(frozen=True)
class PluginContextFactory:
    plugin_registry: PluginRegistry
    driver_registry: PluginDriverRegistry
    secret_service: SecretReadServicePort
    shell_runtime: PluginShellRuntime
    egress: HostConfiguredEgressFactory
    llm_registry: LLMRegistryPort | None = None
    context_secret_resolver_factory: ContextSecretResolverFactory | None = None
    mcp_sign_in: McpSignIn | None = None

    def __call__(
        self,
        instance_key: PluginInstanceKey | None,
        *,
        registry: PluginRegistry | None = None,
        driver_registry: PluginDriverRegistry | None = None,
        context_secret_resolver_factory: ContextSecretResolverFactory | None = None,
    ) -> PluginContext:
        return PluginContext(
            plugin_name="runtime",
            instance_key=instance_key,
            registry=self.plugin_registry if registry is None else registry,
            driver_registry=self.driver_registry
            if driver_registry is None
            else driver_registry,
            secrets=SetupPluginSecretService(self.secret_service),
            egress=self.egress,
            llm_registry=self.llm_registry,
            shell_runtime=self.shell_runtime,
            context_secret_resolver_factory=self.context_secret_resolver_factory
            if context_secret_resolver_factory is None
            else context_secret_resolver_factory,
            mcp_sign_in=self.mcp_sign_in,
        )


__all__ = ["PluginContextFactory"]
