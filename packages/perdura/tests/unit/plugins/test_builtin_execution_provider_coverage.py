from __future__ import annotations

from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.execution.syscall_budget import SyscallCeiling, SyscallEnforcement
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.declaration_document import (
    decode_plugin_declaration_document,
)
from perdura.abi.plugin.ownership import INSTANCE_CONTRIBUTION_OWNER
from perdura.abi.tool.visible_handles import channel_handle_method_contracts
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.declaration_store import shipped_declaration_documents_root
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher


def test_every_builtin_agent_visible_kernel_op_has_exactly_one_provider() -> None:
    dispatcher = VFSDispatcher()
    driver_registry = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=driver_registry,
        )
    )

    declared_ops = {
        op for spec in registry.iter_tool_specs() for op in spec.execution.kernel_ops
    }
    declared_ops.update(
        operation
        for handle_class in registry.iter_handle_classes()
        for method in handle_class.contract.methods
        if method.execution is not None
        for operation in method.execution.kernel_ops
    )

    missing = sorted(
        op
        for op in declared_ops
        if not dispatcher.has_provider(op, owner=INSTANCE_CONTRIBUTION_OWNER)
    )
    assert missing == []


def test_a_wait_the_guard_would_cut_has_no_settle_class() -> None:
    """Only its own provider can say at that limit what did not happen."""

    settling = {
        operation.enforcement
        for path in shipped_declaration_documents_root().glob("*/declarations.json")
        for surface in decode_plugin_declaration_document(path.read_bytes()).tools
        for registrar in surface.kernel_op_registrars
        for operation in registrar.operations
        if operation.ceiling is SyscallCeiling.SETTLE
    }
    assert settling == {SyscallEnforcement.PROVIDER}


def test_shared_channel_contract_uses_its_local_operation_authority() -> None:
    methods = {
        method.name: method for method in channel_handle_method_contracts("channel")
    }

    assert methods["send"].execution is not None
    assert methods["send"].execution.kernel_ops == frozenset(
        {ChannelOperation.SEND.value}
    )
    assert methods["messages"].execution is not None
    assert methods["messages"].execution.kernel_ops == frozenset(
        {ChannelOperation.MESSAGES.value}
    )
