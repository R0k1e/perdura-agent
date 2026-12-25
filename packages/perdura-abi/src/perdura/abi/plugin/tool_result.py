"""Exact Plugin-owned visible projections for recorded tool syscalls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from perdura.abi.execution.agent_failure import agent_error_text
from perdura.abi.execution.syscall import SyscallError, SyscallResult
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    revalidate_closed_frozen_model,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.tool.documentation_snapshot import (
    resolve_recorded_call_name,
)
from perdura.primitive.identities import OperationId, PluginName
from pydantic import (
    BaseModel,
    ConfigDict,
    JsonValue,
    field_validator,
    model_validator,
)

# The one name of the call that asks a person for a permission, in the form
# every guide names a Handle method: its Handle type, then the method. The
# docs snapshot resolves it to the method's contract, and the Agent calls it on
# a Handle of that type it holds. `IMSessionHandle` shares this contract
# (`contract_shared_with`).


class PluginToolResultPayload(BaseModel):
    """One visible projection causally anchored to an internal syscall terminal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    tool_name: str
    result: SyscallResult | None = None
    error: SyscallError | None = None

    @field_validator("tool_name")
    @classmethod
    def _validate_tool_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginToolResultPayload.tool_name must be non-empty")
        return normalized

    @model_validator(mode="after")
    def _require_one_terminal(self) -> PluginToolResultPayload:
        if (self.result is None) == (self.error is None):
            raise ValueError(
                "PluginToolResultPayload requires exactly one result or error"
            )
        return self


class PluginToolResultAgentView(BaseModel):
    """The Agent-visible view of one tool result: the call and its outcome.

    MBX-004/MBX-014, ``agent_projections.toml`` invariant 1. ``tool`` is the
    callable exactly as ``[Capabilities]`` would name it: a module tool's own
    catalog ``qualified_name``, or ``HandleType.method`` for a Handle method,
    resolved from the persisted ``PluginToolResultPayload.tool_name`` through
    :func:`resolve_recorded_call_name` when a docs snapshot is available (it
    is not in Glance's narrower context, so the recorded name passes through
    verbatim there). ``gist`` is what the tool authored for this row: the
    return value for a callable that declared ``value``, the tool's digest for
    one that declared ``digest``. The persisted ``SyscallResult.value`` is that
    gist; the only thing done to it here is that every Handle inside it is
    projected to its state fields (see :func:`_project_returned_value`),
    never its raw identity model.
    ``operation_id`` is deliberately absent here; the persisted
    ``PluginToolResultPayload`` keeps it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool: str
    gist: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="plugin.tool_result.agent_view.gist"),
    ] = None
    error: str | None = None


@dataclass(frozen=True)
class PluginToolResultPresentation:
    """Pure exact presentation owned by one pinned Plugin package."""

    name: PluginName

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        payload = self._payload(message)
        view = _agent_view(payload, context)
        return AgentVisibleMessageProjection(data=normalize_agent_visible_data(view))

    def _payload(self, message: Message) -> PluginToolResultPayload:
        expected_name = plugin_tool_result_message_name(self.name)
        if message.meta.name != expected_name:
            raise ValueError(
                "PluginToolResultPresentation received another Plugin Message; "
                f"expected={expected_name!r} actual={message.meta.name!r}"
            )
        return revalidate_closed_frozen_model(
            message.data,
            model_type=PluginToolResultPayload,
            location=f"PluginToolResultPresentation[{self.name}].payload",
        )


def _agent_view(
    payload: PluginToolResultPayload,
    context: AgentViewContext,
) -> PluginToolResultAgentView:
    tool = _resolved_tool_name(payload.tool_name, context)
    if payload.error is not None:
        # The row is where this failure is stated, so it always states it.
        return PluginToolResultAgentView(
            tool=tool, error=agent_error_text(payload.error, stated_by_row=False)
        )
    if payload.result is None:
        raise ValueError(
            "PluginToolResultPresentation: payload carries neither result nor "
            f"error; tool_name={payload.tool_name!r}"
        )
    return PluginToolResultAgentView(
        tool=tool,
        gist=_project_returned_value(payload.result.value),
    )


def _resolved_tool_name(tool_name: str, context: AgentViewContext) -> str:
    """The call as ``[Capabilities]`` would name it, when a snapshot is in hand.

    Glance builds a narrower ``AgentViewContext`` with no ``tool_docs_snapshot``
    (``app/glance_use_cases.py``), so the recorded name passes through
    unresolved there rather than failing.
    """

    snapshot = context.tool_docs_snapshot
    if snapshot is None:
        return tool_name
    return resolve_recorded_call_name(snapshot, tool_name) or tool_name


def _project_returned_value(value: JsonValue) -> JsonValue:
    """Project every Handle inside a returned value to its state, recursively.

    A Handle crosses the syscall boundary as
    ``BaseHandle.tool_result_data()``'s JSON shape
    (``kernel/task/public_value_projection.py:project_agent_json``): a
    dict marked ``_is_handle=True`` that also carries the Handle's raw
    identity fields (a WorkItem's ``work_item_id`` among them) and its
    ``handle_states``. MBX-004 forbids the identity fields reaching the
    Agent; this keeps only the Handle's type and its declared state --
    ``HandleStates.projection()``, the same reference/session/result
    vocabulary ``[Handles]`` reads -- wherever such a dict appears, returned
    alone, inside a list, or nested in a mapping (MBX-011).
    """

    if isinstance(value, dict):
        if value.get("_is_handle") is True:
            return _project_handle_node(value)
        return {key: _project_returned_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_project_returned_value(item) for item in value]
    return value


def _project_handle_node(node: dict[str, JsonValue]) -> JsonValue:
    handle_type = node.get("handle_type", node.get("type"))
    projected: dict[str, JsonValue] = {"type": handle_type}
    states = node.get("handle_states")
    if isinstance(states, dict):
        projected.update(states)
    return projected


def plugin_tool_result_message_name(name: PluginName) -> MessageName:
    return parse_message_name(f"plugin.{name}.tool_result")


__all__ = [
    "PluginToolResultAgentView",
    "PluginToolResultPayload",
    "PluginToolResultPresentation",
    "plugin_tool_result_message_name",
]
