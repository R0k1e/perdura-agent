"""The application port that installs one Plugin's Python dependencies."""

from __future__ import annotations

from typing import Protocol

from perdura.abi.plugin.manifest import PluginManifest
from perdura.contracts.dashboard.plugins import (
    DashboardPluginDependencyView,
    PluginDependencyState,
)


class PluginDependencyInstallation(Protocol):
    """Reads, starts and stops the one installation the Host runs at a time."""

    async def view(self, manifest: PluginManifest) -> DashboardPluginDependencyView: ...

    async def start(
        self, manifest: PluginManifest
    ) -> DashboardPluginDependencyView: ...

    async def cancel(
        self, manifest: PluginManifest
    ) -> DashboardPluginDependencyView: ...


class UnavailablePluginDependencyInstallation:
    """Explicit unavailable capability for application-only compositions."""

    async def view(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        if not manifest.python_dependencies:
            return DashboardPluginDependencyView(state=PluginDependencyState.READY)
        return await self.start(manifest)

    async def cancel(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        return await self.start(manifest)

    async def start(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        raise ValueError(
            "Plugin dependencies install only in a running Host; "
            f"plugin={manifest.name!r}"
        )


__all__ = [
    "PluginDependencyInstallation",
    "UnavailablePluginDependencyInstallation",
]
