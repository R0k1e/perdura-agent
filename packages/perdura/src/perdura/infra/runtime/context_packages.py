"""Whether the Catalog still holds the Plugin packages a Context works with."""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.inference_reading import active_execution_configurations
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.primitive.identities import PluginName, PluginVersion


class ContextPackagesUnavailable(ValueError):
    """A Context is bound to Catalog packages the Instance does not hold."""

    def __init__(self, packages: tuple[tuple[PluginName, PluginVersion], ...]) -> None:
        self.packages = packages
        named = ", ".join(f"{name}@{version}" for name, version in packages)
        super().__init__(f"Context Plugin packages are missing or changed: {named}")


def require_context_packages(
    state: ContextState,
    catalog: InstancePluginState,
    *,
    builtin_names: frozenset[PluginName],
) -> None:
    """Refuse an owner whose bindings or active Inference lost their package.

    A Builtin name always means the Builtin this Host ships. A binding nothing
    in the running Host answers is released by the Builtin upgrade instead.
    """

    bindings = [
        plugin.binding
        for _, configuration in active_execution_configurations(state)
        for plugin in configuration.plugins
        if plugin.binding is not None
    ]
    if state.record.lifecycle in {ContextLifecycle.OPEN, ContextLifecycle.CLOSING}:
        bindings.extend(state.record.declarations.plugin_bindings)
    missing = {
        (binding.name, binding.version)
        for binding in bindings
        if binding.name not in builtin_names
        and not catalog.resolves_to_no_package(
            binding.name, binding.version, builtin_names=builtin_names
        )
        and (
            (package := catalog.package(binding.name, binding.version)) is None
            or package.content_digest != binding.content_digest
        )
    }
    if missing:
        raise ContextPackagesUnavailable(tuple(sorted(missing)))


__all__ = ["ContextPackagesUnavailable", "require_context_packages"]
