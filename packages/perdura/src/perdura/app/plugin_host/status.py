"""Host-owned Plugin lifecycle status."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from perdura.abi.plugin.surfaces import PluginSurfaceSet


class PluginLoadPhase(StrEnum):
    """Last Plugin load phase observed by the host."""

    VALIDATED = "validated"
    IMPORTED = "imported"
    REGISTERED = "registered"
    SHUTDOWN = "shutdown"


class PluginLoadStatus(StrEnum):
    """Runtime load status for one Plugin."""

    LOADED = "loaded"
    FAILED = "failed"
    UNLOADED = "unloaded"


@dataclass(frozen=True)
class PluginDiagnostic:
    phase: PluginLoadPhase
    message: str
    exception_type: str = ""


@dataclass(frozen=True)
class PluginStatus:
    status: PluginLoadStatus
    phase: PluginLoadPhase
    provided_surfaces: PluginSurfaceSet = frozenset()
    diagnostics: tuple[PluginDiagnostic, ...] = ()

    @property
    def error(self) -> str:
        if not self.diagnostics:
            return ""
        return self.diagnostics[-1].message


__all__ = [
    "PluginDiagnostic",
    "PluginLoadPhase",
    "PluginLoadStatus",
    "PluginStatus",
]
