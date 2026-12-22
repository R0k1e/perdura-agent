"""The Context a CodeRun reads as ``me``, resolved from committed state."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.communication.queries import (
    channel_by_id,
    context_operator_channel,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.grounded_write_gate import grants_for_known_versions
from perdura.kernel.execution.namespace_state import CodeRunContextBinding
from perdura.kernel.execution.runtime_context import (
    StepParentBinding,
    StepSettingsBinding,
)
from perdura.primitive.identities import ContextId


def parent_channel_binding(
    state: ContextState,
    *,
    context_id: ContextId,
) -> StepParentBinding | None:
    """Resolve only the already-created canonical Channel with this Context's parent."""

    parent_context_id = state.record.parent_context_id
    if parent_context_id is None:
        return None
    channel_id = parent_context_channel_id(context_id, parent_context_id)
    channel = channel_by_id(state.communication, channel_id)
    if channel is None or not channel.is_open:
        return None
    expected_members = frozenset(
        {
            context_endpoint_id(context_id),
            context_endpoint_id(parent_context_id),
        }
    )
    actual_members = frozenset(
        membership.endpoint_id
        for membership in state.communication.memberships
        if membership.channel_id == channel_id
    )
    if actual_members != expected_members:
        return None
    return StepParentBinding(
        channel_id=channel_id,
        owner_context_id=context_id,
    )


def code_run_context_binding(
    state: ContextState,
    *,
    workspace: Path,
    agentdir: Path,
    userdir: Path,
    user_timezone: str | None,
    threshold_bytes: int,
    connect_mcp: dict[str, str] | None = None,
) -> CodeRunContextBinding:
    """The ``me`` binding of a Context's CodeRuns at this committed state."""

    context_id = state.record.context_id
    channel = context_operator_channel(state.communication, context_id)
    if channel is None:
        raise ValueError("A CodeRun's Context has no canonical operator Channel")
    return CodeRunContextBinding(
        context_id=context_id,
        instructions=state.record.instructions,
        workspace=workspace,
        agentdir=agentdir,
        userdir=userdir,
        settings=StepSettingsBinding(user_timezone=user_timezone),
        dashboard_channel_id=channel.definition.channel_id,
        parent=parent_channel_binding(state, context_id=context_id),
        grounded_write_grants=grants_for_known_versions(
            state.grounded_write_versions, threshold_bytes=threshold_bytes
        ),
        connect_mcp=connect_mcp or {},
    )


__all__ = ["code_run_context_binding", "parent_channel_binding"]
