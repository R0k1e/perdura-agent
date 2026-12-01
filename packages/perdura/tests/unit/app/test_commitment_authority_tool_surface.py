"""A run that holds no commitments never declares the surface for them.

The withdrawal happens where the module is declared, so the names are absent
from the effective catalogue rather than present and refused: an Agent that
never sees `work` is never told it may not call it. These load the real
`tool-context` and `tool-work` builtin through its canonical package entrypoint, so what is
exercised is the registration the composition root actually performs.
"""

from __future__ import annotations

from helpers.builtin_plugins import load_builtin_plugin
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.plugin.permission import PERMISSIONS_TOOL_MODULE
from perdura.app.ablation_surfaces import WORK_TOOL_MODULE, withdrawn_tool_modules
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.vfs.dispatcher import VFSDispatcher

_WORK_HANDLE_TYPE = "WorkItemHandle"
_CONTEXT_BUILTIN = "tool-context"
_WORK_BUILTIN = "tool-work"


def _registry_after_loading_the_native_builtins(
    withdrawn: frozenset[str],
) -> PluginRegistry:
    registry = PluginRegistry(withdrawn_tool_modules=withdrawn)
    context = PluginContext(
        plugin_name="runtime",
        registry=registry,
        driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        egress=host_configured_egress,
        shell_runtime=default_shell_runtime_services(),
    )
    load_builtin_plugin(context, _CONTEXT_BUILTIN)
    load_builtin_plugin(context, _WORK_BUILTIN)
    return registry


def test_the_complete_runtime_declares_the_work_module() -> None:
    registry = _registry_after_loading_the_native_builtins(frozenset())

    modules = registry.discover_modules()

    assert "agents" in modules
    assert WORK_TOOL_MODULE in modules


def test_a_run_without_commitment_authority_declares_no_work_module() -> None:
    registry = _registry_after_loading_the_native_builtins(
        frozenset({WORK_TOOL_MODULE})
    )

    modules = registry.discover_modules()

    assert "agents" in modules
    assert WORK_TOOL_MODULE not in modules


def test_withdrawing_the_module_takes_its_tools_and_handle_with_it() -> None:
    complete = _registry_after_loading_the_native_builtins(frozenset())
    withdrawn = _registry_after_loading_the_native_builtins(
        frozenset({WORK_TOOL_MODULE})
    )

    complete_handles = {
        handle.contract.handle_type for handle in complete.iter_handle_classes()
    }
    withdrawn_handles = {
        handle.contract.handle_type for handle in withdrawn.iter_handle_classes()
    }
    complete_tools = {
        tool.cls for tool in complete.discover_modules()[WORK_TOOL_MODULE]
    }

    assert _WORK_HANDLE_TYPE in complete_handles
    assert withdrawn_handles == complete_handles - {_WORK_HANDLE_TYPE}
    assert complete_tools
    withdrawn_tools = {
        tool.cls for tools in withdrawn.discover_modules().values() for tool in tools
    }
    assert withdrawn_tools.isdisjoint(complete_tools)


def test_the_complete_runtime_withdraws_only_the_permissions_module() -> None:
    """Permission teaching is always withdrawn. request_approval stays callable."""

    assert withdrawn_tool_modules(AblationPolicy(), chromium_ready=True) == frozenset(
        {PERMISSIONS_TOOL_MODULE}
    )


def test_the_work_module_is_withdrawn_exactly_without_commitment_authority() -> None:
    for level in AblationLevel:
        policy = AblationPolicy(level=level)

        assert (
            WORK_TOOL_MODULE in withdrawn_tool_modules(policy, chromium_ready=True)
        ) is not policy.commitment_authority
