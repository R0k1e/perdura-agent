"""Declaration-only admission and capability-bearing runtime factory contexts.

Installed Plugins are trusted Host code. Admission validates declarations, not
isolation; its stored document contains package-local references and JSON data.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from perdura.abi.plugin.declaration_document import (
        PluginConfigSurfaceDocument,
        PluginDataPlaneSurfaceDocument,
        PluginGatewaySurfaceDocument,
        PluginHookSurfaceDocument,
        PluginMemorySurfaceDocument,
        PluginMessageGuideSurfaceDocument,
        PluginPortSurfaceDocument,
        PluginProviderSurfaceDocument,
        PluginRuntimeConfigSurfaceDocument,
        PluginToolSurfaceDocument,
    )
    from perdura.abi.plugin.declarations import (
        PluginToolSurfaceDeclaration,
        PluginUiSurfaceDeclaration,
    )
    from perdura.abi.plugin.gateway import GatewaySpecSource
    from perdura.abi.plugin.host_cli import HostCliExecutorPort
    from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
    from perdura.abi.plugin.implementation import PluginImplementationResolver
    from perdura.abi.plugin.mcp_oauth import McpSignIn
    from perdura.abi.plugin.ownership import PluginInstanceKey
    from perdura.abi.plugin.package_runtime import PackageCommandPort
    from perdura.abi.plugin.security import ContextSecretResolverFactory
    from perdura.abi.plugin.shell_runtime import (
        OpenOneShotShellProcessPort,
        OpenPersistentShellSessionPort,
        ShellBoundaryViolationDetector,
        ShellExecutionEnvironmentPort,
    )


class PluginSecretService(Protocol):
    """Host secret service exposed to plugins."""

    def read(self, name: str) -> str: ...

    def configured(self, name: str) -> bool: ...


class PluginShellRuntime(Protocol):
    @property
    def execution_environment(self) -> ShellExecutionEnvironmentPort: ...

    def runtime_distributions(self) -> frozenset[str]:
        """The canonical names of the distributions the sealed runtime holds."""
        ...

    @property
    def package_command(self) -> PackageCommandPort: ...

    @property
    def process_registry(self) -> object | None: ...

    @property
    def open_shell_session(self) -> OpenPersistentShellSessionPort: ...

    @property
    def host_cli_executor(self) -> HostCliExecutorPort | None: ...

    @property
    def open_task_shell_process(self) -> OpenOneShotShellProcessPort | None: ...

    @property
    def open_external_shell_process(self) -> OpenOneShotShellProcessPort | None: ...

    @property
    def boundary_violation_detector(self) -> ShellBoundaryViolationDetector: ...


class PluginRuntimeContext(Protocol):
    """Capabilities supplied only to factories after declaration admission.

    Context and Run mutable state belongs to the objects factories return,
    never to package module globals shared by every user of a digest.
    """

    plugin_name: str
    instance_key: PluginInstanceKey | None

    @property
    def secrets(self) -> PluginSecretService: ...

    @property
    def egress(self) -> HostConfiguredEgressFactory:
        """The Host owner of any endpoint this plugin was configured to reach.

        A plugin holds no transport of its own. It names the endpoint its
        configuration gave it and receives the owner of exactly that endpoint,
        so which connections the process opens stays decided by the Host.
        """
        ...

    @property
    def implementations(self) -> PluginImplementationResolver:
        """The Host's resolver for the implementation modules declarations name.

        A runtime factory receives this resolver after admission. All package
        implementations resolve through the shared digest loader; registration
        receives no implementation resolver or other runtime capability.
        """
        ...

    @property
    def shell_runtime(self) -> PluginShellRuntime: ...

    @property
    def context_secret_resolver_factory(self) -> ContextSecretResolverFactory | None:
        """Builds the resolver for the Task a Host-performed call belongs to.

        A plugin whose call may carry a secret reference resolves it through
        this, so the reference means the same value in every module. None
        when the composition root bound no secret authority.
        """
        ...

    @property
    def mcp_sign_in(self) -> McpSignIn | None:
        """Renews the token of an MCP server that an operator signed in to."""
        ...

    @property
    def withdrawn_tool_modules(self) -> frozenset[str]:
        """The tool modules this run withdrew, for text a plugin renders itself."""
        ...

    def host_plugin_registry(self) -> GatewaySpecSource: ...


class PluginContext(Protocol):
    """Declaration methods available only in the admission child.

    Registration emits a digest-bound stored document. Host metadata reads do
    not execute it. Runtime factories receive PluginRuntimeContext separately;
    shared package modules hold no Context or Run mutable state.
    """

    def declare_tool_surface(
        self, declaration: PluginToolSurfaceDeclaration | PluginToolSurfaceDocument
    ) -> None: ...

    def declare_gateway_surface(
        self, declaration: PluginGatewaySurfaceDocument
    ) -> None: ...

    def declare_provider_surface(
        self, declaration: PluginProviderSurfaceDocument
    ) -> None: ...

    def declare_memory_surface(
        self, declaration: PluginMemorySurfaceDocument
    ) -> None: ...

    def declare_port_surface(self, declaration: PluginPortSurfaceDocument) -> None: ...

    def declare_ui_surface(self, declaration: PluginUiSurfaceDeclaration) -> None: ...

    def declare_message_guide_surface(
        self, declaration: PluginMessageGuideSurfaceDocument
    ) -> None: ...

    def declare_hook_surface(self, declaration: PluginHookSurfaceDocument) -> None: ...

    def declare_data_plane_surface(
        self, declaration: PluginDataPlaneSurfaceDocument
    ) -> None: ...

    def declare_plugin_config_surface(
        self, declaration: PluginConfigSurfaceDocument
    ) -> None: ...

    def declare_runtime_config_surface(
        self, declaration: PluginRuntimeConfigSurfaceDocument
    ) -> None: ...


__all__ = [
    "PluginContext",
    "PluginRuntimeContext",
    "PluginSecretService",
    "PluginShellRuntime",
]
