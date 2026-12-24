"""Measurement probes exercise documented contracts through real Agent code."""

from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn, return_expression
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@pytest.mark.anyio
async def test_a_default_wiki_write_and_explicit_directory_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Write and resolve memory stores.",
            'written = await wiki.write("probe-fact.md", type="insight", title="Probe fact", '
            'content="The probe value is 42.", description="When checking memory")\n'
            'hits = await wiki.search("probe value")\n'
            "note = await wiki.read(hits[0])\n"
            'try:\n    await wiki.read("emptydir/")\n'
            "except OperationFailed:\n    ambiguous = True\n"
            "else:\n    ambiguous = False\n"
            'empty = await wiki.read("emptydir/", context=me.get(me.context_id))\n'
            'report = {"written": written, "content": note["content"], '
            '"ambiguous": ambiguous, "empty": empty["content"]}\n',
        ),
        execute_python_turn("Return the memory evidence.", return_expression("report")),
    )
    async with scripted_agent_host(
        store_root=tmp_path / "instance", monkeypatch=monkeypatch, responses=turns
    ) as (client, _inference):
        result = await execute_agent_program(client, "Probe default memory scope")
    assert result.output == {
        "written": "probe-fact.md",
        "content": "The probe value is 42.",
        "ambiguous": True,
        "empty": "",
    }, result
