"""A Host without Chromium tells the Agent the browser is not installed."""

from __future__ import annotations

from helpers.builtin_plugins import register_standard_plugins
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.tool.catalog import (
    ABSENT_MODULE_STATE,
    AgentCapability,
    project_callable_capabilities,
    render_capability_catalog,
)
from perdura.abi.tool.documentation_snapshot import (
    AbsentModuleReason,
    ToolDocsSnapshot,
)
from perdura.app.ablation_surfaces import absent_tool_modules, withdrawn_tool_modules
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.ablation import AblationPolicy
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.tool.docs import ToolDocProvider

INSTALL = "perdura plugin-deps install tool-browser"


def _snapshot(*, chromium_ready: bool) -> ToolDocsSnapshot:
    registry = PluginRegistry(
        withdrawn_tool_modules=withdrawn_tool_modules(
            AblationPolicy(), chromium_ready=chromium_ready
        ),
        absent_tool_modules=absent_tool_modules(chromium_ready=chromium_ready),
    )
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
            shell_runtime=default_shell_runtime_services(),
        )
    )
    return registry.build_tool_docs_snapshot()


def _browser_capabilities(snapshot: ToolDocsSnapshot) -> list[AgentCapability]:
    return [
        capability
        for capability in project_callable_capabilities(snapshot)
        if capability.name == BROWSER_TOOL_MODULE
    ]


def test_an_absent_browser_is_an_unavailable_module_without_callables() -> None:
    snapshot = _snapshot(chromium_ready=False)

    assert snapshot.absent_modules[BROWSER_TOOL_MODULE].reason is (
        AbsentModuleReason.NOT_INSTALLED
    )
    (browser,) = _browser_capabilities(snapshot)
    assert browser.state == ABSENT_MODULE_STATE
    assert browser.members == ()
    assert INSTALL in browser.description
    assert not [spec for spec in snapshot.tool_specs if spec.module == "browser"]
    assert any(
        BROWSER_TOOL_MODULE in row for row in render_capability_catalog((browser,))
    )


def test_man_of_an_absent_browser_states_it_instead_of_an_unknown_target() -> None:
    info = ToolDocProvider(_snapshot(chromium_ready=False)).render(BROWSER_TOOL_MODULE)

    assert info.kind == "module"
    assert INSTALL in info.text


def test_a_host_with_chromium_lists_the_browser_as_a_callable_module_only() -> None:
    snapshot = _snapshot(chromium_ready=True)

    assert snapshot.absent_modules == {}
    (browser,) = _browser_capabilities(snapshot)
    assert browser.state is None
    assert browser.members


def test_other_modules_are_listed_the_same_with_or_without_chromium() -> None:
    def modules(snapshot: ToolDocsSnapshot) -> set[str]:
        return {
            capability.name
            for capability in project_callable_capabilities(snapshot)
            if capability.kind == "module" and capability.name != BROWSER_TOOL_MODULE
        }

    assert modules(_snapshot(chromium_ready=False)) == modules(
        _snapshot(chromium_ready=True)
    )
