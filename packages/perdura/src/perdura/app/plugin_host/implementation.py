"""Bind implementation interfaces to the package's one injected module loader."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from types import ModuleType

from perdura.abi.plugin.implementation import (
    PluginImplementationLoadError,
    PluginImplementationReference,
)
from perdura.abi.plugin.module_reference import (
    PluginModulePackage,
    package_module_reference,
)
from perdura.app.secret_reads import load_beside_the_loop

type PluginModuleImport = Callable[[PluginModulePackage, str], ModuleType]


class PluginImplementations:
    """A scoped interface adapter; the injected loader owns all module lifetime."""

    def __init__(
        self,
        *,
        module_loader: PluginModuleImport | None = None,
        package: PluginModulePackage | None = None,
    ) -> None:
        self._module_loader = module_loader
        self._package = package

    def for_package(self, package: PluginModulePackage) -> PluginImplementations:
        return PluginImplementations(
            module_loader=self._module_loader,
            package=package,
        )

    def resolve[Implementation](
        self, reference: PluginImplementationReference[Implementation]
    ) -> Implementation:
        package = self._package
        if package is None or self._module_loader is None:
            raise PluginImplementationLoadError(
                plugin=reference.plugin,
                module=reference.module,
                cause="implementation resolution requires a bound package and module loader",
            )
        if reference.plugin != package.name:
            raise PluginImplementationLoadError(
                plugin=reference.plugin,
                module=reference.module,
                cause=f"the reference belongs to another package; bound={package.name!r}",
            )
        try:
            local = package_module_reference(
                package, reference.module, "__name__"
            ).module
            load = partial(self._module_loader, package, local)
            # An SDK may take seconds to import, and the Host must go on meanwhile.
            load_beside_the_loop((package.content_digest, local), load)
            module = load()
        except Exception as error:
            raise PluginImplementationLoadError(
                plugin=reference.plugin,
                module=reference.module,
                cause=f"{type(error).__name__}: {error}",
            ) from error
        if not isinstance(module, reference.interface):
            raise PluginImplementationLoadError(
                plugin=reference.plugin,
                module=reference.module,
                cause=(
                    "the module does not provide the interface its declarations "
                    f"call; interface={reference.interface.__qualname__!r}"
                ),
            )
        return module


__all__ = ["PluginImplementations", "PluginModuleImport"]
