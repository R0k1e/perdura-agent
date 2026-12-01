"""A handle class that no production import path pulls in.

Used to prove that Handle-class resolution is decided by the declared registry
rather than by which modules happened to be imported before restore.
"""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleSpec,
)
from pydantic import Field


class DeferredHandle(BaseHandle):
    """A resource handle whose module is imported only through the registry."""

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="DeferredHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Control one deferred test resource.",
        visible_prefix="deferred",
        resource_type="deferred_resource",
        identity_fields=("deferred_id",),
        lifecycle_kind=HandleLifecycleKind.RESOURCE,
    )

    deferred_id: str = Field(frozen=True)


__all__ = ["DeferredHandle"]
