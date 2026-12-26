"""Whether the Catalog still holds the Plugin packages a Context works with."""

from __future__ import annotations

from contextlib import suppress

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.rows import PLUGIN_BINDING, active_inference, context_of
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import PluginName, PluginVersion


class ContextPackagesUnavailable(ValueError):
    """A Context is bound to Catalog packages the Instance does not hold."""

    def __init__(self, packages: tuple[tuple[PluginName, PluginVersion], ...]) -> None:
        self.packages = packages
        named = ", ".join(f"{name}@{version}" for name, version in packages)
        super().__init__(f"Context Plugin packages are missing or changed: {named}")


def require_context_packages(
    rows: RowReader,
    catalog: InstancePluginState,
    *,
    builtin_names: frozenset[PluginName],
) -> None:
    """Refuse an owner whose bindings or active Inference lost their package.

    A Builtin name always means the Builtin this Host ships. A binding nothing
    in the running Host answers is released by the Builtin upgrade instead. A row
    that does not read names no package here; what needs the row is refused.
    """

    bindings: list[PluginBinding] = []
    active = active_inference(rows)
    if active is not None:
        with suppress(StoredRowInvalid):
            bindings.extend(
                plugin.binding
                for plugin in kept_configuration(rows, active.configuration_ref).plugins
                if plugin.binding is not None
            )
    if context_of(rows).lifecycle in {ContextLifecycle.OPEN, ContextLifecycle.CLOSING}:
        bindings.extend(row for _number, row in rows.sound(PLUGIN_BINDING, RowPage()))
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
