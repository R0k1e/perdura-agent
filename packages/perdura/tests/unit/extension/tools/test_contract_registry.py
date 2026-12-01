from __future__ import annotations

from functools import cache

import pytest
from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.handle import ResultCapability
from perdura.abi.tool.registration import ContractRegistry
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleMethodSpec,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolSpec,
    ToolTier,
)
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher


def _state_method() -> HandleMethodSpec:
    return HandleMethodSpec(
        name="state",
        description="Return handle state.",
        signature="async def state() -> HandleStateResultDict",
        executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        kernel_ops=frozenset({"handle.state"}),
        result_authority=MessageAuthority.RUNTIME,
    )


def _demo_handle_spec() -> HandleSpec:
    return HandleSpec(
        handle_type="DemoHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one demo resource.",
        visible_prefix="demo",
        resource_type="demo",
        identity_fields=("demo_id",),
        custom_methods=(_state_method(),),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(HandleScalarProjection(display_key="demo_id"),)
            ),
        ),
    )


def _tool_spec() -> ToolSpec:
    return ToolSpec(
        name="create",
        module="demo",
        description="Create a demo handle.",
        tier=ToolTier.SIGNED,
        signature="await demo.create() -> DemoHandle",
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="DemoHandle",
        result_authority=MessageAuthority.RUNTIME,
    )


def test_registry_accepts_python_handler_executor_kind() -> None:
    registry = ContractRegistry()
    method = HandleMethodSpec(
        name="complex",
        description="Run a complex method.",
        signature="async def complex() -> {ok: bool}",
        executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )
    registry.register_handle(
        _demo_handle_spec().model_copy(
            update={"custom_methods": (_state_method(), method)}
        )
    )

    registry.validate_references()


def test_registry_accepts_async_handle_target_with_async_result() -> None:
    registry = ContractRegistry()
    registry.register_handle(
        HandleSpec(
            handle_type="OperationHandle",
            tier=HandleDisclosureTier.CHAIN,
            description="Control one asynchronous operation.",
            visible_prefix="operation",
            resource_type="operation",
            identity_fields=("operation_id",),
            protocols=(
                AsyncResultProtocol(
                    gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
                ),
            ),
        )
    )
    registry.register_tool(
        _tool_spec().model_copy(
            update={
                "return_kind": ToolReturnKind.ASYNC_HANDLE,
                "handle_type": "OperationHandle",
            }
        )
    )

    registry.validate_references()


def test_registry_rejects_async_handle_target_without_async_result() -> None:
    registry = ContractRegistry()
    registry.register_handle(_demo_handle_spec())
    registry.register_tool(
        _tool_spec().model_copy(update={"return_kind": ToolReturnKind.ASYNC_HANDLE})
    )

    with pytest.raises(
        ValueError,
        match=r"demo\.create.*ASYNC_HANDLE.*DemoHandle.*AsyncResult",
    ):
        registry.validate_references()


def test_registry_accepts_declared_handle_collection_element_type() -> None:
    registry = ContractRegistry()
    registry.register_handle(_demo_handle_spec())
    registry.register_tool(
        _tool_spec().model_copy(
            update={"return_kind": ToolReturnKind.HANDLE_COLLECTION}
        )
    )

    registry.validate_references()


def test_registry_accepts_async_handle_target_with_a_result_capability() -> None:
    """A Handle whose class yields a result read later, with no AsyncResult."""

    registry = ContractRegistry()
    registry.register_handle(_demo_handle_spec().registered(result_capability=True))
    registry.register_tool(
        _tool_spec().model_copy(update={"return_kind": ToolReturnKind.ASYNC_HANDLE})
    )

    registry.validate_references()


@cache
def _live_registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry


def test_every_future_shaped_call_of_the_live_catalog_declares_async_handle() -> None:
    """FUTURE-SHAPED-CALLS-DECLARE-ASYNC-HANDLE, read from the live catalog.

    A producer whose Handle yields a result read later is future-shaped; the
    catalog loaded at all, so ContractRegistry accepted every such producer.
    """

    registry = _live_registry()
    contracts = registry.contract_registry
    handle_types = tuple(spec.handle_type for spec in registry.list_handle_specs())
    read_later = {
        handle_type
        for handle_type in handle_types
        if contracts.get_handle(handle_type).result_read_later
    }

    def producer(name: str) -> tuple[ToolReturnKind, str]:
        owner, _, member = name.partition(".")
        if owner in handle_types:
            method = next(
                method
                for method in contracts.get_handle(owner).methods
                if method.name == member
            )
            return method.return_kind, method.return_handle_type
        tool = contracts.get_tool(name)
        return tool.return_kind, tool.handle_type

    for name in (
        "shell.sudo",
        "shell.external",
        "ShellSessionHandle.spawn",
        "PageHandle.wait_for_load_state",
        "PageHandle.wait_for_function",
        "PageHandle.wait_for_url",
        "PageHandle.wait_for_event",
        "LocatorHandle.wait_for",
        "LocatorHandle.wait_for_function",
        "UserChannelHandle.request_approval",
        "UserChannelHandle.request_confirmation",
        "UserChannelHandle.request_input",
        "UserChannelHandle.request_secret",
        "UserChannelHandle.request_choice",
        "UserChannelHandle.request_choices",
    ):
        return_kind, handle_type = producer(name)
        assert return_kind is ToolReturnKind.ASYNC_HANDLE, name
        assert handle_type in read_later, name
    for handle_type in handle_types:
        spec = contracts.get_handle(handle_type)
        handle_class = registry.handle_classes.resolve(spec.handle_type)
        if issubclass(handle_class, ResultCapability):
            assert spec.result_read_later, spec.handle_type
