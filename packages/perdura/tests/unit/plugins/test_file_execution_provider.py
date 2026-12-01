from __future__ import annotations

from helpers.builtin_plugins import builtin_implementations, register_standard_plugins
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.file.driver import FileDriver


def test_file_plugin_declares_exact_execution_providers_with_its_tool_surface() -> None:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )

    # CAT-004: `show` is
    # a bare top-level primitive (module=""), not module-owned -- the `file`
    # module dissolved since `show` was its only tool.
    file_specs = tuple(
        spec for spec in registry.iter_tool_specs() if spec.name == "show"
    )
    assert len(file_specs) == 1
    assert file_specs[0].module == ""
    assert tuple(
        registration.name
        for registration in FileDriver(
            implementations=builtin_implementations("tool-file")
        ).ops()
    ) == (
        "file.python_io",
        "file.show",
        "observation.show",
    )
