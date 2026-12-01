from __future__ import annotations

from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.tool_result import (
    PluginToolResultAgentView,
    PluginToolResultPayload,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict


class _State(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: int = 1


def test_exact_plugin_transform_preserves_guide_without_state_authority() -> None:
    definition = build_plugin_tool_result_definition(
        PluginName("tool-shell"), scope=MessageScope.CONTEXT
    )
    payload = PluginToolResultPayload(
        operation_id=OperationId("operation-1"),
        tool_name="shell.spawn",
        result=SyscallResult(value={"exit_code": 0}),
    )
    message = Message(
        meta=MessageMeta(
            id=MessageId("visible-1"),
            name=definition.name,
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
    presentation = build_plugin_tool_result_presentation(PluginName("tool-shell"))
    visible = presentation.projector(message, AgentViewContext())
    assert not hasattr(visible, "guide")
    assert not hasattr(definition, "transform")
    state = _State()
    assert definition.reducer(state, message) == state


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
