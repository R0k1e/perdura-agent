from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from perdura.abi.execution.current_context import (
    get_sandbox_ctx_optional,
    set_sandbox_ctx,
)
from perdura.plugins.builtin.work.tools.work_tool_defs import WorkCreateTool


def _mailbox_item(message_id):
    return SimpleNamespace(meta={"message_id": message_id})


async def _ref_payload(value):
    context = MagicMock()
    context.sys_call = AsyncMock(
        return_value={
            "context_id": "context",
            "work_item_id": "work",
            "goal": "Read source",
        }
    )
    previous = get_sandbox_ctx_optional()
    set_sandbox_ctx(context)
    try:
        await WorkCreateTool()(
            "Read source", done_when="The cited message is read", refs=[value]
        )
    finally:
        set_sandbox_ctx(previous)
    operation, payload = context.sys_call.call_args.args
    assert operation == "work.create"
    return payload


@pytest.mark.anyio
async def test_runtime_mailbox_wrapper_reduces_to_source_id() -> None:
    item = _mailbox_item("mailbox-77")
    assert (await _ref_payload(item))["initial_refs"] == ["mailbox-77"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value",
    [
        "mailbox-13",
        42,
        object(),
        ["mailbox-13"],
        None,
    ],
)
async def test_non_mailbox_value_is_rejected(value: object) -> None:
    with pytest.raises(ValueError):
        await _ref_payload(value)
