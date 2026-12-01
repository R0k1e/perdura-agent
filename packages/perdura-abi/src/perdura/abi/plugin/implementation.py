"""Typed module interfaces resolved inside an admitted Plugin package."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.tool.results import KernelError
from perdura.primitive.identities import PluginName


@dataclass(frozen=True)
class PluginImplementationReference[Implementation]:
    """One implementation module a plugin's declarations call into.

    ``interface`` is the runtime-checkable Protocol the declarations call the
    module through, so its interface is checked before use. Installed Plugin
    code remains trusted Host code; interface validation provides no isolation.
    ``module`` names source inside this exact package; a Builtin may use its own
    source prefix. It never selects installed code.
    """

    plugin: PluginName
    module: str
    interface: type[Implementation]


class PluginImplementationResolver(Protocol):
    """A package-bound interface adapter over the one process module loader."""

    def resolve[Implementation](
        self, reference: PluginImplementationReference[Implementation]
    ) -> Implementation: ...


class PluginImplementationLoadError(KernelError):
    """The use that needed a plugin's implementation could not load it."""

    def __init__(self, *, plugin: PluginName, module: str, cause: str) -> None:
        self.plugin = plugin
        self.module = module
        self.cause = cause
        super().__init__(
            f"plugin {plugin!r} could not load its implementation module "
            f"{module!r}: {cause}"
        )


__all__ = [
    "PluginImplementationLoadError",
    "PluginImplementationReference",
    "PluginImplementationResolver",
]
