"""Handle classes a test already imported, loaded through a package like any other."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.sandbox_bindings import ClassBindingSpec
from perdura.abi.tool.handle import BaseHandle
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.kernel.execution.handle_registry import (
    HandleClassRegistry,
    handle_spec_for_class,
)
from perdura.primitive.identities import PluginContentDigest, PluginName

_ROOT = Path(__file__).with_name("held_handle_package")
_PACKAGE = PluginModulePackage(
    name=PluginName("held-handles"),
    content_digest=PluginContentDigest(
        sha256((_ROOT / "held.py").read_bytes()).hexdigest()
    ),
    root=_ROOT,
)
_HELD: dict[str, type[BaseHandle]] = {}


def held_handle_class(name: str) -> type[BaseHandle]:
    """The class one binding names; the package asks this when it is loaded."""

    held = _HELD.get(name)
    if held is None:
        raise AttributeError(name)
    return held


def held_handle_binding(handle_class: type[BaseHandle]) -> ClassBindingSpec:
    """Hold the class and name it; two classes of one name stay two."""

    name = f"{handle_class.__name__}_{id(handle_class)}"
    _HELD[name] = handle_class
    return ClassBindingSpec(module="held", cls=name, package=_PACKAGE)


def hold_handle_class(
    registry: HandleClassRegistry, handle_class: type[BaseHandle]
) -> None:
    """Declare the class, so that the registry resolves to this very object."""

    registry.bind_resolver(PLUGIN_MODULE_LOADER.resolve)
    contract = handle_spec_for_class(handle_class)
    module = handle_class.__module__
    registry.declare(
        held_handle_binding(handle_class),
        contract,
        abi_identity=(
            f"{module}:{handle_class.__qualname__}"
            if module.startswith("perdura.abi.")
            else None
        ),
    )
