"""Narrow runtime installation capability used during Plugin registration."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.ownership import PluginContributionOwner


class StartedRuntime(Protocol):
    @property
    def acquired(self) -> object | None:
        """The object the package's factory made, or None before its first use."""
        ...


@runtime_checkable
class PluginDriverRegistry(Protocol):
    def track_runtime(self, runtime: StartedRuntime, *, owner: str) -> None: ...

    def install_execution_registrar(
        self,
        registrar: PluginKernelOpRegistrar,
        *,
        owner: str,
        scope: PluginContributionOwner,
        module: str | None = None,
    ) -> None: ...

    def release_owner(self, owner: str) -> None: ...


__all__ = ["PluginDriverRegistry", "StartedRuntime"]
