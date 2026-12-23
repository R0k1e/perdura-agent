"""Sandbox helpers for WorkItem public names and last-name cancel."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.kernel.execution.handle_introspection import handle_type_name
from perdura.kernel.execution.work_item_public_name import (
    WORK_ITEM_HANDLE_TYPE,
    mint_work_item_public_name,
)


def is_work_item_handle(value: object) -> bool:
    return handle_type_name(value) == WORK_ITEM_HANDLE_TYPE


def work_item_id_of(value: object) -> str | None:
    if not is_work_item_handle(value):
        return None
    item_id = getattr(value, "work_item_id", None)
    if not isinstance(item_id, str) or not item_id:
        return None
    return item_id


def public_work_item_ids(
    agent_layer: Mapping[str, object],
    kernel_layer: Mapping[str, object],
) -> dict[str, str]:
    """``work_item_id -> public_name`` for every public WorkItem binding."""

    bound: dict[str, str] = {}
    for layer in (kernel_layer, agent_layer):
        for name, value in layer.items():
            if not isinstance(name, str):
                continue
            item_id = work_item_id_of(value)
            if item_id is None:
                continue
            bound[item_id] = name
    return bound


def taken_public_names(
    agent_layer: Mapping[str, object],
    kernel_layer: Mapping[str, object],
) -> set[str]:
    names = {name for name in kernel_layer if isinstance(name, str)}
    names.update(name for name in agent_layer if isinstance(name, str))
    names.add("me")
    return names


def mint_for_handle(
    handle: object,
    *,
    agent_layer: Mapping[str, object],
    kernel_layer: Mapping[str, object],
) -> str:
    goal = str(getattr(handle, "goal", "") or "")
    return mint_work_item_public_name(
        goal, taken_public_names(agent_layer, kernel_layer)
    )
