"""The application port that installs one Plugin's Python dependencies."""

from __future__ import annotations

from typing import Protocol

from perdura.abi.plugin.manifest import PluginManifest
from perdura.contracts.dashboard.plugins import (
    DashboardPluginDependencyView,
    PluginDependencyState,
)


class PluginDependencyInstallation(Protocol):
    """Reads and starts the one installation the Host runs at a time."""

    def view(self, manifest: PluginManifest) -> DashboardPluginDependencyView: ...

    def start(self, manifest: PluginManifest) -> DashboardPluginDependencyView: ...


class UnavailablePluginDependencyInstallation:
    """Explicit unavailable capability for application-only compositions."""

    def view(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        if not manifest.python_dependencies:
            return DashboardPluginDependencyView(state=PluginDependencyState.READY)
        return self.start(manifest)

    def start(self, manifest: PluginManifest) -> DashboardPluginDependencyView:
        raise ValueError(
            "Plugin dependencies install only in a running Host; "
            f"plugin={manifest.name!r}"
        )


__all__ = [
    "PluginDependencyInstallation",
    "UnavailablePluginDependencyInstallation",
]
