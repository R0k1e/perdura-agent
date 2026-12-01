"""Narrow runtime installation capability used during Plugin registration."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from perdura.abi.plugin.host_ports import PluginKernelOpRegistrar
from perdura.abi.plugin.ownership import PluginContributionOwner


@runtime_checkable
class PluginDriverRegistry(Protocol):
    def install_execution_registrar(
        self,
        registrar: PluginKernelOpRegistrar,
        *,
        owner: str,
        scope: PluginContributionOwner,
        module: str | None = None,
    ) -> None: ...

    def release_owner(self, owner: str) -> None: ...


__all__ = ["PluginDriverRegistry"]
