"""An Agent tracks work and reads its values without ceremony calls.

Through a real Host and a scripted model: `work.create` starts the WorkItem,
so `complete` follows with no `start`; a value longer than one line is shown
whole, one item per line, in the next request; and every request offers the code tool
for one call per answer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)

pytestmark = pytest.mark.contract_family("runtime.work")

_ROWS = 40

_TURNS = (
    execute_python_turn(
        "Record the work and read the rows.",
        'item = await work.create("Summarize the rows")\n'
        f'rows = [{{"n": i, "label": "row " + str(i)}} for i in range({_ROWS})]\n'
        "rows",
    ),
    execute_python_turn(
        "Complete the work.",
        "after = await item.complete()\nphase = after['phase']\n"
        + return_expression("phase"),
    ),
)


def _offers_one_call(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    choice = payload.get("tool_choice")
    return payload.get("parallel_tool_calls") is False or (
        isinstance(choice, dict) and choice.get("disable_parallel_tool_use") is True
    )


def _tool_results(payload: object) -> list[dict[str, object]]:
    """Every code tool result a request carries, decoded."""

    found: list[dict[str, object]] = []

    def visit(node: object) -> None:
        if isinstance(node, dict):
            for item in node.values():
                visit(item)
        elif isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, str) and node.startswith('{"code_run_id"'):
            decoded = json.loads(node)
            if isinstance(decoded, dict):
                found.append(decoded)

    visit(payload)
    return found


@pytest.mark.anyio
async def test_work_completes_without_start_and_a_long_value_is_read_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_agent_host(
        store_root=tmp_path / "instance", monkeypatch=monkeypatch, responses=_TURNS
    ) as (client, inference):
        result = await execute_agent_program(client, "Summarize the rows")

    assert result.output == "completed", result
    payloads = inference.received_payloads
    assert payloads and all(_offers_one_call(payload) for payload in payloads)
    # The rows are about 1,500 characters as JSON, past the old one-line cut.
    (value,) = [
        settled["value"]
        for settled in _tool_results(payloads[1])
        if isinstance(settled.get("value"), str)
    ]
    assert value.startswith("[{'n': 0, 'label': 'row 0'},\n {'n': 1")
    assert f"'row {_ROWS - 1}'" in value
