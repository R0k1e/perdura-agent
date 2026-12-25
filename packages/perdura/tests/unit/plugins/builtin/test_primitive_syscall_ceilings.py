"""Local primitive budgets remain distinct from bounded secret settlement."""

import pytest
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.plugins.builtin.context.execution_provider import ContextExecutionProvider
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)


def _primitive_registrations():
    return {
        registration.name: registration
        for registration in PrimitiveExecutionProvider().ops()
    }


def _context_registrations():
    return {
        registration.name: registration
        for registration in ContextExecutionProvider().ops()
    }


def test_secret_store_is_registered_settle() -> None:
    assert (
        _context_registrations()[ContextHostOperation.STORE_SECRET.value].ceiling
        is SyscallCeiling.SETTLE
    )


@pytest.mark.parametrize(
    "operation",
    (
        ContextHostOperation.LIST,
        ContextHostOperation.LIST,
        ContextHostOperation.SEARCH,
        ContextHostOperation.SETTINGS_SCHEMA,
        ContextHostOperation.SETTINGS,
        ContextHostOperation.CONFIGURE,
        ContextHostOperation.SECRETS,
        ContextHostOperation.CANCEL,
        ContextHostOperation.HISTORY,
        ContextHostOperation.ENABLE_PLUGIN,
        ContextHostOperation.CONFIGURE_PLUGIN,
        ContextHostOperation.DISABLE_PLUGIN,
    ),
)
def test_local_state_primitive_ops_are_bounded_by_the_step(
    operation: ContextHostOperation,
) -> None:
    registrations = _primitive_registrations()
    assert {registration.ceiling for registration in registrations.values()} == {
        SyscallCeiling.LOCAL
    }
    local_operation = _context_registrations()[operation.value]
    assert local_operation.name == operation.value
    assert local_operation.ceiling is SyscallCeiling.LOCAL


def test_only_a_remote_plugin_source_is_bounded_by_a_clock() -> None:
    """A package's own work is as long as the machine's load makes it."""

    assert {
        registration.name
        for registration in PluginExecutionProvider.operation_declarations()
        if registration.ceiling is not SyscallCeiling.LOCAL
    } == {
        PluginOperation.SEARCH.value,
        PluginOperation.PREPARE_REMOTE_INSTALL.value,
        PluginOperation.INSTALL_REMOTE.value,
    }


def _management_tool(tool_type, wire):
    tool = tool_type()
    tool.setup(wire)
    return tool
