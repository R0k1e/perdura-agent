"""Config projection binder for owner-scoped Plugin registrations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.plugin.browser import BrowserConfig
from perdura.abi.plugin.runtime_settings import (
    BrowserRuntimeConfigReader,
    EffectiveMcpServer,
    McpEffectiveServersReader,
    PackageMcpServer,
    RuntimeConfigSecretBindingMetadataPort,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.security import NamedSecretBindings
from perdura.app.plugin_host.runtime_config_binding import (
    PluginRuntimeConfigBinding,
)

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


@dataclass
class _ConfigProjectionBinder:
    browser_runtime_config_reader_owner: str = ""
    browser_runtime_config_reader_value: BrowserRuntimeConfigReader | None = None
    mcp_effective_servers_reader_owner: str = ""
    mcp_effective_servers_reader_value: McpEffectiveServersReader | None = None

    def register_browser_runtime_config_reader(
        self,
        reader: BrowserRuntimeConfigReader,
        *,
        owner: str,
    ) -> None:
        existing = self.browser_runtime_config_reader_value
        if existing is not None and existing != reader:
            raise ValueError(
                "_ConfigProjectionBinder.register_browser_runtime_config_reader: "
                f"duplicate reader owner={owner!r}"
            )
        self.browser_runtime_config_reader_value = reader
        self.browser_runtime_config_reader_owner = owner

    def register_mcp_effective_servers_reader(
        self,
        reader: McpEffectiveServersReader,
        *,
        owner: str,
    ) -> None:
        existing = self.mcp_effective_servers_reader_value
        if existing is not None and existing != reader:
            raise ValueError(
                "_ConfigProjectionBinder.register_mcp_effective_servers_reader: "
                f"duplicate reader owner={owner!r}"
            )
        self.mcp_effective_servers_reader_value = reader
        self.mcp_effective_servers_reader_owner = owner

    def read_browser_runtime_config(
        self,
        service: ToolRuntimeConfigServicePort,
    ) -> BrowserConfig:
        reader = self.browser_runtime_config_reader_value
        if reader is None:
            return BrowserConfig()
        return reader(
            self._owner_bound_service(
                service,
                self.browser_runtime_config_reader_owner,
            )
        )

    def read_mcp_effective_servers(
        self,
        service: ToolRuntimeConfigServicePort,
        package_servers: tuple[PackageMcpServer, ...],
    ) -> tuple[EffectiveMcpServer, ...]:
        reader = self.mcp_effective_servers_reader_value
        if reader is None:
            return ()
        bound = self._owner_bound_service(
            service,
            self.mcp_effective_servers_reader_owner,
        )
        if not isinstance(bound, RuntimeConfigSecretBindingMetadataPort):
            raise TypeError("MCP metadata requires actual secret binding provenance")
        return reader(
            bound,
            package_servers,
            secret_bindings=NamedSecretBindings(bound.read_secret_bindings()),
        )

    @staticmethod
    def _owner_bound_service(
        service: ToolRuntimeConfigServicePort,
        owner: str,
    ) -> ToolRuntimeConfigServicePort:
        if isinstance(service, PluginRuntimeConfigBinding):
            return service
        return PluginRuntimeConfigBinding(service, owner)

    def unregister_owner(self, owner: str) -> None:
        if self.browser_runtime_config_reader_owner == owner:
            self.browser_runtime_config_reader_owner = ""
            self.browser_runtime_config_reader_value = None
        if self.mcp_effective_servers_reader_owner == owner:
            self.mcp_effective_servers_reader_owner = ""
            self.mcp_effective_servers_reader_value = None


def register_browser_runtime_config_reader(
    self: PluginRegistry,
    reader: BrowserRuntimeConfigReader,
    *,
    owner: str,
) -> None:
    if not owner:
        raise ValueError(
            "PluginRegistry.register_browser_runtime_config_reader: "
            "owner must be non-empty"
        )
    self._config_projection_binder.register_browser_runtime_config_reader(
        reader,
        owner=owner,
    )


def read_browser_runtime_config(
    self: PluginRegistry,
    service: ToolRuntimeConfigServicePort,
) -> BrowserConfig:
    return self._config_projection_binder.read_browser_runtime_config(service)


def register_mcp_effective_servers_reader(
    self: PluginRegistry,
    reader: McpEffectiveServersReader,
    *,
    owner: str,
) -> None:
    if not owner:
        raise ValueError(
            "PluginRegistry.register_mcp_effective_servers_reader: "
            "owner must be non-empty"
        )
    self._config_projection_binder.register_mcp_effective_servers_reader(
        reader,
        owner=owner,
    )


def read_mcp_effective_servers(
    self: PluginRegistry,
    service: ToolRuntimeConfigServicePort,
    package_servers: tuple[PackageMcpServer, ...],
) -> tuple[EffectiveMcpServer, ...]:
    return self._config_projection_binder.read_mcp_effective_servers(
        service, package_servers
    )
