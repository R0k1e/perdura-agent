"""A tool result that only repeats what the calling code holds is not a row.

ACK-ROW-IS-NOT-A-ROW and NOT-READY-READ-IS-NOT-A-ROW. Admission is
``message_is_inbox_eligible`` over the registration each Plugin actually publishes, for
several Plugins and Handle kinds, because the rule belongs to none of them.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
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
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
    SchemaVersion,
)

# (plugin directory, published Plugin name, the call that returns the Handle,
# the Handle type it returns): one row per Plugin whose calls return a pending
# asynchronous Handle.
_PENDING_HANDLE_CALLS = (
    ("shell", "tool-shell", "ShellSessionHandle.spawn", "ShellInvocationHandle"),
    ("mcp", "tool-mcp", "MCPHandle.call", "MCPCallHandle"),
    ("web", "tool-web", "web.download", "WebDownloadHandle"),
    (
        "browser",
        "tool-browser",
        "PageHandle.wait_for_load_state",
        "BrowserWaitHandle",
    ),
)


def _plugin_module(directory: str) -> ModuleType:
    path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "perdura"
        / "plugins"
        / "builtin"
        / directory
        / "dev.perdura"
        / "plugin.py"
    )
    spec = importlib.util.spec_from_file_location(
        f"{directory}_plugin_definitions", path
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load plugin definitions from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _definitions(directory: str):
    plugin = _plugin_module(directory)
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
        tool_name="tool.call",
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
    plugin: str,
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
            name=parse_message_name(f"plugin.{plugin_name(plugin)}.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("acknowledgement-row-test"),
            ),
            at=OccurredAt(2.0),
        ),
        data=payload,
    )


def _eligible(directory: str, message: Message) -> bool:
    state = _state(str(message.data.operation_id))
    return message_is_inbox_eligible(
        state,
        state.run(RUN_ID),
        SchemaVersion(1),
        message,
        _definitions(directory),
    )


def _handle(handle_type: str, result: str | None) -> dict[str, object]:
    states: dict[str, object] = {"reference": "present"}
    if result is not None:
        states["result"] = result
    return {
        "type": handle_type,
        "_is_handle": True,
        "handle_type": handle_type,
        "operation_id": "handle-op-1",
        "handle_states": states,
    }


def _raised(exception_type: str, tool_name: str) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("visible_tool_call_failed"),
        developer=DeveloperDiagnostic(summary=f"{exception_type}('raised')"),
        agent_sentence=f"{exception_type}('raised')",
        details={"tool_name": tool_name, "exception_type": exception_type},
    )


@pytest.mark.parametrize(
    ("directory", "plugin", "call", "handle_type"), _PENDING_HANDLE_CALLS
)
def test_a_pending_handle_acknowledgement_is_not_admitted(
    directory: str, plugin: str, call: str, handle_type: str
) -> None:
    acknowledgement = _message(
        plugin, "op-call", call, value=_handle(handle_type, "pending")
    )
    completed = _message(
        plugin, "op-completed", call, value=_handle(handle_type, "completed")
    )
    handles = _message(plugin, "op-list", call, value=[_handle(handle_type, "pending")])

    assert _eligible(directory, acknowledgement) is False
    assert _eligible(directory, completed) is True
    assert _eligible(directory, handles) is True


@pytest.mark.parametrize(
    ("directory", "plugin", "call", "handle_type"), _PENDING_HANDLE_CALLS
)
def test_a_not_ready_read_is_not_admitted_and_another_failure_is(
    directory: str, plugin: str, call: str, handle_type: str
) -> None:
    get = f"{handle_type}.get"
    not_ready = _message(plugin, "op-wait", get, error=_raised("HandleNotReady", get))
    failed = _message(plugin, "op-fail", get, error=_raised("RuntimeError", get))

    assert _eligible(directory, not_ready) is False
    assert _eligible(directory, failed) is True


def test_a_handle_without_a_result_state_is_admitted() -> None:
    session = _message(
        "tool-shell",
        "op-session",
        "shell.new_session",
        value=_handle("ShellSessionHandle", None),
    )

    assert _eligible("shell", session) is True


def test_mcp_list_stays_admitted() -> None:
    listed = _message(
        "tool-mcp", "op-list", "MCPHandle.list", value=[{"name": "get_flight_info"}]
    )

    assert _eligible("mcp", listed) is True
