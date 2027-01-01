from __future__ import annotations

from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import (
    PluginToolResultAgentView,
    PluginToolResultPayload,
    PluginToolResultPresentation,
    plugin_tool_result_message_name,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RuntimeComponentId,
)


def test_a_plugin_presents_the_result_of_its_own_tool() -> None:
    payload = PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name="shell.spawn",
        result=SyscallResult(value={"exit_code": 0}),
    )
    message = Message(
        meta=MessageMeta(
            id=MessageId("visible-1"),
            name=plugin_tool_result_message_name(PluginName("tool-shell")),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
            ),
            at=OccurredAt(1.0),
            caused_by=MessageId("internal-terminal"),
        ),
        data=payload,
    )
    visible = PluginToolResultPresentation(PluginName("tool-shell"))(
        message, AgentViewContext()
    )
    assert visible.data == {
        "tool": "shell.spawn",
        "gist": {"exit_code": 0},
        "error": None,
    }


def test_agent_view_carries_the_result_under_gist_not_returned() -> None:
    """MBX-008: the field is named `gist`, not `returned`.

    `returned` framed this content as *the call's return value belonging in
    the Mailbox*, but the Mailbox carries a reference, not the value; `gist` is a
    bounded, Agent-facing summary, not `SyscallResult.value` itself.
    """

    view = PluginToolResultAgentView(tool="shell.get", gist={"exit_code": 0})
    assert view.gist == {"exit_code": 0}
    assert not hasattr(view, "returned")
    assert "gist" in PluginToolResultAgentView.model_fields
