"""The Context history reader behind ``me.history`` and the ``history`` of Handles."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject
from perdura.primitive.identities import ContextId
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)
_JSON_ROWS = TypeAdapter(list[JsonObject])


async def read_context_history(
    context_id: ContextId,
    *,
    limit: int = 20,
    step_seq: int | None = None,
    before: str | None = None,
    work_item_id: str | None = None,
    subscription_id: str | None = None,
    refs: Sequence[str] | None = None,
) -> JsonObject:
    """Read exact records of ``context_id`` through ``ContextHostOperation.HISTORY``."""

    if refs and step_seq is not None:
        raise ValueError("History refs cannot be combined with a Step index")
    if refs:
        return _JSON_OBJECT.validate_python(
            await get_sandbox_ctx().sys_call(
                ContextHostOperation.HISTORY.value,
                {"context_id": str(context_id), "refs": [str(ref) for ref in refs]},
            )
        )
    arguments: JsonObject = {"context_id": str(context_id), "limit": limit}
    if step_seq is not None:
        arguments["step_seq"] = step_seq
    if before is not None:
        arguments["before"] = before
    if work_item_id is not None:
        arguments["work_item_id"] = work_item_id
    if subscription_id is not None:
        arguments["subscription_id"] = subscription_id
    result = _JSON_OBJECT.validate_python(
        await get_sandbox_ctx().sys_call(
            ContextHostOperation.HISTORY.value,
            arguments,
        )
    )
    page: JsonObject = {
        "n": result["n"],
        "items": [
            {key: value for key, value in row.items() if key != "step_id"}
            for row in _JSON_ROWS.validate_python(result["items"])
        ],
    }
    if "next_before" in result:
        page["next_before"] = result["next_before"]
    return page


__all__ = ["read_context_history"]
