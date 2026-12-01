"""Sandbox helpers for WorkItem public names and last-name cancel."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.kernel.execution.handle_introspection import handle_type_name
from perdura.kernel.execution.work_item_public_name import (
    WORK_ITEM_HANDLE_TYPE,
    mint_work_item_public_name,
)

_TERMINAL_WORK_PHASES = frozenset({"completed", "cancelled"})


def is_work_item_handle(value: object) -> bool:
    return handle_type_name(value) == WORK_ITEM_HANDLE_TYPE


def work_item_id_of(value: object) -> str | None:
    if not is_work_item_handle(value):
        return None
    item_id = getattr(value, "work_item_id", None)
    if not isinstance(item_id, str) or not item_id:
        return None
    return item_id


def is_open_work_item_handle(value: object) -> bool:
    if not is_work_item_handle(value):
        return False
    phase = str(getattr(value, "phase", "") or "")
    return phase not in _TERMINAL_WORK_PHASES


def abandoned_cancel_payload(handle: object) -> JsonObject | None:
    """The ``work.cancel`` payload last-name delete submits, or None."""

    item_id = work_item_id_of(handle)
    if item_id is None:
        return None
    command_payload = getattr(handle, "_command_payload", None)
    if callable(command_payload):
        payload = command_payload(result="abandoned")
        if isinstance(payload, dict):
            return validate_json_object_projection(
                payload, location="last-name WorkItem cancel"
            )
    return validate_json_object_projection(
        {"work_item_id": item_id, "result": "abandoned"},
        location="last-name WorkItem cancel",
    )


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


def last_public_name_of_open_item(
    *,
    name: str,
    value: object,
    agent_layer: Mapping[str, object],
    kernel_layer: Mapping[str, object],
) -> JsonObject | None:
    """Payload to cancel if ``name`` is the last public binding of an OPEN item."""

    if not is_open_work_item_handle(value):
        return None
    item_id = work_item_id_of(value)
    if item_id is None:
        return None
    for layer in (agent_layer, kernel_layer):
        for other_name, other_value in layer.items():
            if other_name == name or not isinstance(other_name, str):
                continue
            if work_item_id_of(other_value) == item_id:
                return None
    return abandoned_cancel_payload(value)


def merge_pending_cancel(
    pending: list[JsonObject], payload: JsonObject
) -> list[JsonObject]:
    item_id = str(payload.get("work_item_id") or "")
    if not item_id:
        return pending
    if any(str(existing.get("work_item_id") or "") == item_id for existing in pending):
        return pending
    return [*pending, payload]
