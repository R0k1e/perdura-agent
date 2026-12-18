"""The Context's own Channel Handles, shared by Step and CodeRun ``me``."""

from __future__ import annotations

from perdura.kernel.execution.handle_registry import resolve_declared_handle_class
from perdura.kernel.execution.namespace_state import (
    StepDashboardHandle,
    StepParentChannelHandle,
)
from perdura.kernel.execution.runtime_context import StepParentBinding
from perdura.primitive.identities import ContextId


def build_dashboard_handle(
    channel_id: str, owner_context_id: ContextId
) -> StepDashboardHandle:
    """``me.dashboard``: the Context's own Channel to the person it serves."""

    handle_class = resolve_declared_handle_class("ChannelHandle")
    handle = handle_class.model_validate(
        {
            "channel_id": channel_id,
            "owner_context_id": owner_context_id,
            "person_present": True,
        }
    )
    if not isinstance(handle, StepDashboardHandle):
        raise TypeError(
            "build_dashboard_handle: resolved handle lacks dashboard "
            f"identity contract; handle_type={type(handle).__qualname__!r}"
        )
    return handle


def build_parent_channel_handle(
    binding: StepParentBinding | None,
) -> StepParentChannelHandle | None:
    """``me.parent``: the canonical Channel with the parent Context, if any."""

    if binding is None:
        return None
    handle_class = resolve_declared_handle_class("ChannelHandle")
    handle = handle_class.model_validate(
        {
            "channel_id": str(binding.channel_id),
            "owner_context_id": binding.owner_context_id,
        }
    )
    if not isinstance(handle, StepParentChannelHandle):
        raise TypeError(
            "Declared ChannelHandle lacks its native parent Channel identity"
        )
    return handle


__all__ = ["build_dashboard_handle", "build_parent_channel_handle"]
