"""The Context a CodeRun reads as ``me``, resolved from its rows."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.channel_rows import is_member
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.rows import (
    CHANNEL,
    GROUNDED_WRITE_VERSION,
    MEMBERSHIP,
    context_of,
)
from perdura.kernel.execution.grounded_write_gate import grants_for_known_versions
from perdura.kernel.execution.namespace_state import CodeRunContextBinding
from perdura.kernel.execution.runtime_context import (
    StepParentBinding,
    StepSettingsBinding,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ChannelId


def code_run_context_binding(
    rows: RowReader,
    *,
    workspace: Path,
    agentdir: Path,
    userdir: Path,
    user_timezone: str | None,
    threshold_bytes: int,
    connect_mcp: dict[str, str] | None = None,
) -> CodeRunContextBinding:
    """The ``me`` binding of a Context's CodeRuns, all of it at one position."""

    context = context_of(rows)
    own = context.context_id
    dashboard = operator_channel_id(own)
    if not (
        _is_open(rows, dashboard)
        and is_member(rows, dashboard, context_endpoint_id(own))
        and is_member(rows, dashboard, dashboard_endpoint_id(own))
    ):
        raise ValueError("A CodeRun's Context has no canonical operator Channel")
    return CodeRunContextBinding(
        context_id=own,
        instructions=context.instructions,
        workspace=workspace,
        agentdir=agentdir,
        userdir=userdir,
        settings=StepSettingsBinding(user_timezone=user_timezone),
        dashboard_channel_id=dashboard,
        parent=parent_channel_binding(rows, context),
        grounded_write_grants=grants_for_known_versions(
            rows.all(GROUNDED_WRITE_VERSION), threshold_bytes=threshold_bytes
        ),
        connect_mcp=connect_mcp or {},
    )


def parent_channel_binding(
    rows: RowReader, context: ContextMetadata
) -> StepParentBinding | None:
    """The canonical Channel with the parent, when it exists and holds only the two."""

    parent = context.parent_context_id
    if parent is None:
        return None
    channel_id = parent_context_channel_id(context.context_id, parent)
    members = {
        row.endpoint_id for row in rows.where(MEMBERSHIP, "channel", str(channel_id))
    }
    if not _is_open(rows, channel_id) or members != {
        context_endpoint_id(context.context_id),
        context_endpoint_id(parent),
    }:
        return None
    return StepParentBinding(channel_id=channel_id, owner_context_id=context.context_id)


def _is_open(rows: RowReader, channel_id: ChannelId) -> bool:
    channel = rows.get(CHANNEL, str(channel_id))
    return channel is not None and channel.is_open


__all__ = ["code_run_context_binding", "parent_channel_binding"]
