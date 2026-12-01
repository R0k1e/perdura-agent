"""One MCP invocation admits one mailbox row (MCP-ROW-001, MCP-ROW-003).

Admission is ``message_is_inbox_eligible`` over the registration
``message_presentations`` on the MCP plugin actually publishes.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

from helpers.declared_waker_fixtures import (
    RUN_ID,
    STEP_ID,
    state_with_active_step,
    tool_operation,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationPhase,
    OperationRecord,
    OperationState,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.handle import handle_tool_result_name_for_spec
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.inbox_projection import message_is_inbox_eligible
from perdura.plugins.builtin.mcp.handles import MCPCallHandle, MCPHandle
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    SchemaVersion,
)

_PLUGIN = plugin_name("tool-mcp")
_TOOL_RESULT = parse_message_name(f"plugin.{_PLUGIN}.tool_result")
_CALL = handle_tool_result_name_for_spec(MCPHandle.contract, "call")
_GET = handle_tool_result_name_for_spec(MCPCallHandle.contract, "get")
_LIST = handle_tool_result_name_for_spec(MCPHandle.contract, "list")


def _plugin_module():
    path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "perdura"
        / "plugins"
        / "builtin"
        / "mcp"
        / "dev.perdura"
        / "plugin.py"
    )
    spec = importlib.util.spec_from_file_location("mcp_plugin_definitions", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load MCP plugin definitions from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _definitions():
    plugin = _plugin_module()
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    for definition in plugin.message_definitions(scope=MessageScope.CONTEXT):
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=plugin.message_presentations(),
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return definitions


def _operation(operation_id: str) -> OperationRecord:
    return tool_operation(
        operation_id=operation_id,
        tool_name="mcp.call",
        run_id=RUN_ID,
        step_id=STEP_ID,
        phase=OperationPhase.SETTLED,
        syscall_name=SyscallName("tool.outcome"),
    )


def _state(*operation_ids: str) -> ContextState:
    state = state_with_active_step()
    return state.model_copy(
        update={
            "operations": OperationState(
                operations=tuple(
                    _operation(operation_id) for operation_id in operation_ids
                )
            )
        }
    )


def _message(
    operation_id: str,
    tool_name: str,
    *,
    value: object | None = None,
    error: SyscallError | None = None,
) -> Message:
    payload = PluginToolResultPayload(
        operation_id=OperationId(operation_id),
        tool_name=tool_name,
        result=None if error is not None else SyscallResult(value=value),
        error=error,
    )
    return Message(
        meta=MessageMeta(
            id=MessageId(f"result-{operation_id}-{tool_name}"),
            name=_TOOL_RESULT,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("mcp-row-test"),
            ),
            at=OccurredAt(2.0),
        ),
        data=payload,
    )


def _eligible(message: Message) -> bool:
    state = _state(str(message.data.operation_id))
    return message_is_inbox_eligible(
        state,
        state.run(RUN_ID),
        SchemaVersion(1),
        message,
        _definitions(),
    )


def _handle_not_ready() -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("visible_tool_call_failed"),
        developer=DeveloperDiagnostic(summary="HandleNotReady('Handle is not ready')"),
        agent_sentence="HandleNotReady('Handle is not ready')",
        details={
            "tool_name": _GET,
            "exception_type": "HandleNotReady",
        },
    )


def test_a_pending_call_is_not_admitted_and_a_returned_get_is() -> None:
    """MCP-ROW-001: the call acknowledgement is not a mailbox row."""

    pending = _message(
        "op-call",
        _CALL,
        value={
            "type": "MCPCallHandle",
            "_is_handle": True,
            "handle_type": "MCPCallHandle",
            "operation_id": "mcp-op-1",
            "handle_states": {"reference": "present", "result": "pending"},
        },
    )
    returned = _message(
        "op-get",
        _GET,
        value=[{"type": "text", "text": "ok"}],
    )

    assert _eligible(pending) is False
    assert _eligible(returned) is True


def test_handle_not_ready_get_is_not_admitted_and_another_failure_is() -> None:
    """MCP-ROW-003: HandleNotReady posts no failed get row."""

    not_ready = _message("op-wait", _GET, error=_handle_not_ready())
    failed = _message(
        "op-fail",
        _GET,
        error=SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode("visible_tool_call_failed"),
            developer=DeveloperDiagnostic(summary="RuntimeError('mcp tool failed')"),
            agent_sentence="RuntimeError('mcp tool failed')",
            details={"tool_name": _GET, "exception_type": "RuntimeError"},
        ),
    )

    assert _eligible(not_ready) is False
    assert _eligible(failed) is True


def test_mcp_list_stays_admitted() -> None:
    listed = _message("op-list", _LIST, value=[{"name": "get_flight_info"}])

    assert _eligible(listed) is True
