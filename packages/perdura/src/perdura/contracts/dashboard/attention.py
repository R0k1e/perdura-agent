"""Immutable Dashboard attention payloads."""

from __future__ import annotations

from perdura.abi.observability import (
    AttentionGroupView,
)
from pydantic import ConfigDict, RootModel


class DashboardAttentionListResponse(RootModel[tuple[AttentionGroupView, ...]]):
    """Attention groups, newest occurrence first."""

    model_config = ConfigDict(frozen=True)

    root: tuple[AttentionGroupView, ...] = ()
