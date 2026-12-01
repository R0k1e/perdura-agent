"""Handle object introspection without importing concrete tool handle classes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TypeGuard

from perdura.abi.tool.handle import BaseHandle, handle_states
from perdura.abi.tool.specification import HandleLifecycleKind, HandleSpec
from perdura.kernel.execution.handle_registry import handle_spec_for_type_name


def is_handle_value(value: object) -> TypeGuard[BaseHandle]:
    """A plain ``bool`` at runtime; ``TypeGuard`` only lets a caller's ``if``
    or guard-and-continue narrow ``value`` to ``BaseHandle`` statically,
    exactly what every real call site (including one iterating a list/tuple/
    dict of unknown-typed elements, MBX-011) already relies on."""

    return isinstance(value, BaseHandle)


def handle_type_name(value: object) -> str:
    if is_handle_value(value):
        contract = getattr(type(value), "contract", None)
        if isinstance(contract, HandleSpec) and contract.handle_type:
            return contract.handle_type
        return type(value).__name__
    if isinstance(value, Mapping):
        raw_map = {str(key): item for key, item in value.items()}
        if raw_map.get("_is_handle") is not True:
            return ""
        raw_type = raw_map.get("handle_type") or raw_map.get("type")
        if isinstance(raw_type, str):
            return raw_type
        return ""
    return ""


def handle_lifecycle_kind(value: object) -> HandleLifecycleKind:
    if is_handle_value(value):
        contract = getattr(type(value), "contract", None)
        if isinstance(contract, HandleSpec):
            return contract.lifecycle_kind
        return HandleLifecycleKind.RESOURCE
    handle_type = handle_type_name(value)
    if not handle_type:
        return HandleLifecycleKind.RESOURCE
    return handle_spec_for_type_name(handle_type).lifecycle_kind


def is_resource_handle_value(value: object) -> bool:
    return handle_lifecycle_kind(value) is HandleLifecycleKind.RESOURCE


def is_logical_view_handle_value(value: object) -> bool:
    return handle_lifecycle_kind(value) is HandleLifecycleKind.LOGICAL_VIEW


def handle_state_summary(value: object) -> str:
    """Render every state a handle object declares, or nothing for a non-handle."""

    if not isinstance(value, BaseHandle):
        return ""
    return handle_states(value).describe()


__all__ = [
    "handle_lifecycle_kind",
    "handle_state_summary",
    "handle_type_name",
    "is_handle_value",
    "is_logical_view_handle_value",
    "is_resource_handle_value",
]
