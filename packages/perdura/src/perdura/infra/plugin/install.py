"""Pinned Plugin registration composition without runtime backing injection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.plugin.context import PluginShellRuntime
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.mcp_oauth import McpSignIn
from perdura.abi.plugin.ownership import PluginInstanceKey
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.abi.tool.documentation_snapshot import AbsentModule
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.host_services import (
    SecretReadServicePort,
    SetupPluginSecretService,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginStatus
from perdura.infra.plugin.manager import PluginManager, PluginPackageLoader
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry

if TYPE_CHECKING:
    from perdura.kernel.agent.llm_registry import LLMRegistryPort


@dataclass(frozen=True)
class PluginRuntimeRegistries:
    """The one live Plugin registration catalog."""

    plugin_registry: PluginRegistry


def create_plugin_runtime_registries(
    *,
    withdrawn_tool_modules: frozenset[str],
    absent_tool_modules: Mapping[str, AbsentModule] | None = None,
) -> PluginRuntimeRegistries:
    return PluginRuntimeRegistries(
        plugin_registry=PluginRegistry(
            withdrawn_tool_modules=withdrawn_tool_modules,
            absent_tool_modules=absent_tool_modules or {},
        )
    )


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


def load_plugins(
    *,
    plugin_registry: PluginRegistry,
    driver_registry: PluginDriverRegistry,
    secret_service: SecretReadServicePort,
    llm_registry: LLMRegistryPort | None = None,
    target_names: frozenset[str] | None = None,
    package_loader: PluginPackageLoader,
    shell_runtime: PluginShellRuntime,
    egress: HostConfiguredEgressFactory,
    context_secret_resolver_factory: ContextSecretResolverFactory | None = None,
) -> tuple[PluginStatus, ...]:
    """Load declarations only; execution enters through Actor Commands."""

    context_factory = PluginContextFactory(
        plugin_registry=plugin_registry,
        driver_registry=driver_registry,
        secret_service=secret_service,
        shell_runtime=shell_runtime,
        egress=egress,
        llm_registry=llm_registry,
        context_secret_resolver_factory=context_secret_resolver_factory,
    )
    statuses = PluginManager(
        context_factory(None),
        package_loader=package_loader,
    ).load_plugins(
        target_names=target_names,
    )
    return statuses


__all__ = [
    "PluginContextFactory",
    "PluginRuntimeRegistries",
    "create_plugin_runtime_registries",
    "load_plugins",
]
