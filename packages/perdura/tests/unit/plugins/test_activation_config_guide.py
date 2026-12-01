"""A failed activation's tool result names workspace.plugins.configure (MBX-011).

Scenario ``a_failed_activation_names_configure``: this closes the gap another
agent's slice of this same package left recorded in the deviation ledger
(``mbx-011-activation-guide-registration-blocked``) -- the guide contribution
could only be wired from ``dev.perdura/plugin.py``'s ``register()``.
"""

from __future__ import annotations

from helpers.builtin_plugins import load_builtin_plugin
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallResult,
)
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.plugin.activation_config_guide import (
    plugin_activation_config_guide,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

_TOOL_RESULT_NAME = parse_message_name("plugin.plugin.tool_result")
_RUNTIME_SOURCE = EndpointMessageSource(
    kind=MessageSourceKind.ENDPOINT, endpoint_id="task:t1"
)


def _tool_docs():
    registry = PluginRegistry()
    driver_registry = RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None)
    # The "tool-context" package declares the `workspace` module that
    # `workspace.plugins` is a child of.
    for name in ("plugin", "tool-context"):
        load_builtin_plugin(
            PluginContext(
                plugin_name=name,
                registry=registry,
                driver_registry=driver_registry,
                shell_runtime=default_shell_runtime_services(),
            ),
            name,
        )
    return AgentViewContext(tool_docs_snapshot=registry.build_tool_docs_snapshot())


def _tool_result_message(error: SyscallError | None) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("activation-result"),
            name=_TOOL_RESULT_NAME,
            source=_RUNTIME_SOURCE,
            at=OccurredAt(1.0),
        ),
        data=PluginToolResultPayload(
            operation_id=OperationId("op-activate-1"),
            tool_name="workspace.plugins.enable",
            error=error,
        ),
    )


def _missing_config_error(plugin: str, field: str) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code="plugin_activation_failed",
        developer=DeveloperDiagnostic(
            summary=f"plugin_use_cases.py:activate: PluginRequiredConfigMissingError name={plugin!r}"
        ),
        agent_sentence=(
            f"Plugin {plugin!r} is missing required configuration field {field!r}."
        ),
        details={
            "activation_message_id": "msg-1",
            "phase": "callbacks",
            "exception_type": "PluginRequiredConfigMissingError",
            "message": "irrelevant developer text",
            "agent_sentence": (
                f"Plugin {plugin!r} is missing required configuration field {field!r}."
            ),
        },
    )


def test_missing_config_activation_names_plugin_configure() -> None:
    context = _tool_docs()
    message = _tool_result_message(_missing_config_error("email", "api_key"))

    guide = plugin_activation_config_guide(message, context)

    assert len(guide) == 1


def test_a_different_activation_failure_gets_no_guide() -> None:
    context = _tool_docs()
    error = SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code="plugin_activation_failed",
        developer=DeveloperDiagnostic(
            summary="plugin_use_cases.py:activate: ImportError name='email'"
        ),
        agent_sentence="Plugin 'email' failed to import its entrypoint module.",
        details={
            "activation_message_id": "msg-1",
            "phase": "import",
            "exception_type": "ImportError",
            "message": "irrelevant developer text",
        },
    )
    message = _tool_result_message(error)

    assert plugin_activation_config_guide(message, context) == ()


def test_a_successful_activation_gets_no_guide() -> None:
    context = _tool_docs()
    message = Message(
        meta=MessageMeta(
            id=MessageId("activation-result"),
            name=_TOOL_RESULT_NAME,
            source=_RUNTIME_SOURCE,
            at=OccurredAt(1.0),
        ),
        data=PluginToolResultPayload(
            operation_id=OperationId("op-activate-1"),
            tool_name="workspace.plugins.enable",
            result=SyscallResult(value={"status": "active"}),
        ),
    )

    assert plugin_activation_config_guide(message, context) == ()


def test_no_tool_docs_snapshot_renders_nothing() -> None:
    message = _tool_result_message(_missing_config_error("email", "api_key"))
    assert plugin_activation_config_guide(message, AgentViewContext()) == ()
