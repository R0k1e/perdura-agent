"""Context tools keep durable targets separate from invocation identities."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.builtin_plugins import load_builtin_plugin
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.context import ReferenceMode
from perdura.abi.context_capabilities import ContextCapabilitiesView
from perdura.abi.execution.context_operations import (
    ContextHistoryRequest,
    ContextHostOperation,
)
from perdura.abi.execution.python_value import PythonValueTransfer
from perdura.abi.plugin.host_ports import PreparedEffect
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.context.execution_provider import ContextExecutionProvider
from perdura.plugins.builtin.context.tools import AgentCreateTool, WorkspaceOpenTool
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle
from perdura.plugins.builtin.work.tools.work_item_state import work_item_state
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    ResourceId,
    RunId,
)
from pydantic import TypeAdapter


def test_builtin_package_registers_native_context_tools_and_handles() -> None:
    registry = PluginRegistry()
    context = PluginContext(
        plugin_name="runtime",
        registry=registry,
        driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        egress=host_configured_egress,
        shell_runtime=default_shell_runtime_services(),
    )
    status = load_builtin_plugin(context, "tool-context")
    assert status.status is PluginLoadStatus.LOADED, status.error

    assert {
        tool.contract.name for tool in registry.discover_modules()["workspace"]
    } == {
        "list",
        "open",
    }
    assert {
        handle.contract.handle_type for handle in registry.iter_handle_classes()
    } == {
        "AgentHandle",
        "CommunicationMessageHandle",
    }
    assert {tool.contract.name for tool in registry.discover_modules()["agents"]} == {
        "create"
    }
    snapshot = registry.build_tool_docs_snapshot()
    capabilities = snapshot.shape_docs["ContextCapabilitiesDict"]
    assert tuple(field.name for field in capabilities.fields) == tuple(
        ContextCapabilitiesView.model_fields
    )
    reference = snapshot.shape_docs["ContextReferenceDict"]
    execution_identity_fields = {"run_id", "origin_run_id", "owner_run_id"}
    exposed_reference_fields = {field.name for field in reference.fields}
    assert exposed_reference_fields & execution_identity_fields == set()
    assert {tool.qualified_name for tool in snapshot.tool_specs} == {
        "agents.create",
        "workspace.list",
        "workspace.open",
        "workspace.settings.schema",
        "workspace.settings.read",
        "workspace.settings.configure",
        "workspace.plugins.enable",
        "workspace.plugins.configure",
        "workspace.plugins.disable",
        "workspace.secrets.list",
        "workspace.secrets.store",
        "workspace.secrets.delete",
        "instance.secrets.delete",
        "instance.plugins.enable",
        "instance.plugins.disable",
        "instance.plugins.configure",
        "instance.settings.write",
    }


@pytest.mark.asyncio
async def test_attach_reference_keeps_generic_handle_state_and_exact_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = MagicMock()
    ctx.context_id = ContextId("parent")
    ctx.sys_call = AsyncMock(return_value={"accepted": True})
    monkeypatch.setattr("perdura.abi.tool.agent_handle.get_sandbox_ctx", lambda: ctx)
    receiver = AgentHandle(context_id=ContextId("research"))
    before = receiver.reference
    receipt = await receiver.attach_reference(
        AgentHandle(context_id=ContextId("library")),
        resource=ResourceId("paper"),
        mode=ReferenceMode.PINNED,
        version=MessageId("published-version"),
    )
    assert receipt == {"accepted": True}
    assert receiver.reference is before


@pytest.mark.asyncio
async def test_create_exports_typed_values_and_uses_committed_identity() -> None:
    ctx = MagicMock()
    ctx.context_id = ContextId("parent")
    ctx.export_python_value.return_value = PythonValueTransfer(
        shared_memory_uid="value"
    )
    ctx.value_excerpt.return_value = "{'topic': 'actors'}"
    ctx.sys_call = AsyncMock(
        return_value={
            "context_id": "research",
            "operation_id": "op-next",
        }
    )
    tool = AgentCreateTool()
    tool.setup(ctx)
    handle = await tool(
        "Compare sources",
        args={"topic": "actors"},
        returns=list[str],
    )
    assert handle.context_id == ContextId("research")
    assert handle.operation_id == "op-next"
    operation, payload = ctx.sys_call.call_args.args
    assert operation == "agents.create"
    assert payload["arguments_excerpt"] == "{'topic': 'actors'}"
    assert payload["return_contract_transfer"] == {"shared_memory_uid": "value"}


@pytest.mark.asyncio
async def test_invalid_creation_does_not_dispatch() -> None:
    ctx = MagicMock()
    ctx.context_id = ContextId("parent")
    ctx.export_python_value.return_value = PythonValueTransfer(
        shared_memory_uid="value"
    )
    ctx.sys_call = AsyncMock()
    tool = AgentCreateTool()
    tool.setup(ctx)
    with pytest.raises(ValueError):
        await tool(" ")
    ctx.sys_call.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_without_arguments_does_not_render_an_arguments_excerpt() -> None:
    ctx = MagicMock()
    ctx.context_id = ContextId("parent")
    ctx.export_python_value.return_value = PythonValueTransfer(
        shared_memory_uid="value"
    )
    ctx.sys_call = AsyncMock(
        return_value={
            "context_id": "research",
            "operation_id": "op-no-args",
        }
    )
    tool = AgentCreateTool()
    tool.setup(ctx)

    await tool(
        "Use no caller arguments.",
    )

    operation, payload = ctx.sys_call.call_args.args
    assert operation == "agents.create"
    assert payload["arguments_excerpt"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("files", [[], ["/work/comparison.md"]])
async def test_completion_returns_the_item_after_state(
    monkeypatch: pytest.MonkeyPatch, files: list[str]
) -> None:
    ctx = MagicMock()
    latest = (
        {"title": "Comparison", "version": 1, "files": files, "at": 3.0}
        if files
        else None
    )
    ctx.sys_call = AsyncMock(
        return_value={
            "context_id": "research",
            "work_item_id": "comparison",
            "phase": "completed",
            "result": latest,
            "active_subscriptions": [],
        }
    )
    monkeypatch.setattr(
        "perdura.plugins.builtin.work.tools.work_handle_tools.get_sandbox_ctx",
        lambda: ctx,
    )
    handle = WorkItemHandle(
        context_id="research", work_item_id="comparison", phase="active"
    )
    result = await handle.complete(title="Comparison", files=files)
    assert result["phase"] == "completed"
    assert handle.result == latest
    assert ctx.sys_call.call_args.args[0] == "work.complete"
    assert ctx.sys_call.call_args.args[1]["files"] == files


def test_an_item_states_its_latest_result_version() -> None:
    latest = {"title": "Comparison", "version": 2, "files": ["report.md"], "at": 3.0}
    handle = WorkItemHandle(
        context_id="research", work_item_id="comparison", result=latest
    )
    assert work_item_state(handle)["result"] == latest


@pytest.mark.asyncio
async def test_context_cancel_controls_current_work_without_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = MagicMock()
    ctx.context_id = ContextId("parent")
    ctx.sys_call = AsyncMock(return_value={"context_id": "research", "paused": False})
    monkeypatch.setattr("perdura.abi.tool.agent_handle.get_sandbox_ctx", lambda: ctx)
    handle = AgentHandle(context_id=ContextId("research"))
    receipt = await handle.cancel()
    assert receipt == {"context_id": "research", "paused": False}
    assert ctx.sys_call.call_args.args == (
        "agents.cancel",
        {"context_id": "research"},
    )


@pytest.mark.asyncio
async def test_registered_provider_preserves_native_caller_and_explicit_target() -> (
    None
):
    ctx = MagicMock()
    ctx.context_id = ContextId("parent")
    ctx.context_id = ContextId("caller-context")
    ctx.run_id = RunId("caller-run")
    ctx.operation_id = OperationId("source-operation")
    ctx.context_operations = MagicMock()

    async def read_history(request: ContextHistoryRequest, context: object):
        return {"context_id": request.context_id}

    async def prepare(operation, request, *, caller, ctx):
        if (
            caller.context_id != ContextId("caller-context")
            or operation is not ContextHostOperation.HISTORY
        ):
            raise PermissionError("Unexpected native caller")
        return PreparedEffect(
            provider_input=request, _execute=read_history, requirements=()
        )

    ctx.context_operations.prepare = prepare
    ctx.request.name = ContextHostOperation.HISTORY.value
    registration = next(
        operation
        for operation in ContextExecutionProvider().ops()
        if operation.name == ContextHostOperation.HISTORY.value
    )
    if registration.prepare is None:
        raise AssertionError("Context operation has no preparation boundary")
    prepared = await registration.prepare({"context_id": "target"}, ctx)
    result = await prepared.invoke(ctx)
    assert result == {"context_id": "target"}


def _creation_return_contract_context() -> MagicMock:
    context = MagicMock()
    context.context_id = ContextId("parent")
    context.export_python_value.return_value = PythonValueTransfer(
        shared_memory_uid="shm-1"
    )
    context.value_excerpt.return_value = "{}"
    context.sys_call = AsyncMock(
        return_value={
            "context_id": "child-context",
            "operation_id": "operation-2",
        }
    )
    return context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "returns", [list[str], dict[str, int], tuple[str, ...], str | None]
)
async def test_context_creation_admits_parameterized_returns(returns: object) -> None:
    context = _creation_return_contract_context()
    tool = AgentCreateTool()
    tool.setup(context)
    handle = await tool("Return typed paths.", returns=returns)
    assert handle.context_id == "child-context"
    assert handle.operation_id == "operation-2"
    exported = [call.args[0] for call in context.export_python_value.call_args_list]
    assert any(isinstance(item, TypeAdapter) for item in exported)


@pytest.mark.asyncio
@pytest.mark.parametrize("returns", [object(), "list[str]", ["a"]])
async def test_context_creation_refuses_a_non_annotation_returns(
    returns: object,
) -> None:
    context = _creation_return_contract_context()
    tool = AgentCreateTool()
    tool.setup(context)
    with pytest.raises(TypeError):
        await tool("Return typed paths.", returns=returns)


def _open_tool() -> tuple[WorkspaceOpenTool, MagicMock]:
    ctx = MagicMock()
    ctx.context_id = ContextId("personal")
    ctx.export_python_value.return_value = PythonValueTransfer(
        shared_memory_uid="value"
    )
    ctx.value_excerpt.return_value = None
    ctx.sys_call = AsyncMock(
        return_value={"context_id": "workspace", "operation_id": "op-open"}
    )
    tool = WorkspaceOpenTool()
    tool.setup(ctx)
    return tool, ctx


@pytest.mark.asyncio
async def test_open_sends_a_path_folder_and_a_model() -> None:
    tool, ctx = _open_tool()
    await tool("Tidy the project.", folder=Path("/projects/notes"), model="second")
    operation, payload = ctx.sys_call.call_args.args
    assert operation == "workspace.open"
    assert payload["folder"] == "/projects/notes"
    assert payload["model_id"] == "second"


@pytest.mark.asyncio
async def test_open_without_folder_or_model_sends_neither() -> None:
    tool, ctx = _open_tool()
    await tool("Tidy the project.")
    _operation, payload = ctx.sys_call.call_args.args
    assert payload["folder"] is None
    assert payload["model_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("folder", "model", "error"),
    [
        (42, None, TypeError),
        (" ", None, ValueError),
        (None, "", ValueError),
        (None, 7, ValueError),
    ],
)
async def test_open_with_an_invalid_folder_or_model_does_not_dispatch(
    folder: object, model: object, error: type[Exception]
) -> None:
    tool, ctx = _open_tool()
    with pytest.raises(error):
        await tool("Tidy the project.", folder=folder, model=model)  # type: ignore[arg-type]
    ctx.sys_call.assert_not_awaited()
