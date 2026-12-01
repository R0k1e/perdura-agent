"""Root and child first Steps receive directly usable everyday call contracts."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _owner_rows(capabilities: str, owner: str) -> list[str]:
    lines = capabilities.splitlines()
    start = next(
        index
        for index, line in enumerate(lines)
        if re.match(rf"\s*(?:module )?{re.escape(owner)}:", line)
    )
    indent = len(lines[start]) - len(lines[start].lstrip())
    rows: list[str] = []
    for line in lines[start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= indent:
            break
        rows.append(line)
    return rows


@pytest.mark.asyncio(loop_scope="session")
async def test_root_and_child_first_steps_show_everyday_signatures(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Delegate the value.",
            'item = await work.create("Receive the child value.", done_when="The child value was read.")\n'
            "await item.start()\n"
            'child = await agents.create("Return 7.", returns=int)\n'
            "await item.wait(child)\nawait suspend()",
        ),
        execute_python_turn("Return the value.", "return 7"),
        execute_python_turn(
            "Read the child value.",
            "value = await child.result()\nawait item.complete()",
        ),
        execute_python_turn("Return the child value.", "return value"),
    )
    async with scripted_agent_host(
        store_root=module_temp_root / "instance",
        monkeypatch=monkeypatch,
        responses=turns,
    ) as (client, inference):
        report = await execute_agent_program(client, "Delegate and return 7.")
        assert report.output == 7
        first_steps = inference.received_payloads[:2]
        assert len(first_steps) == 2
        for payload in first_steps:
            (system,) = (
                text for text in _strings(payload) if "[Capabilities]\n" in text
            )
            capabilities = system.partition("[Capabilities]\n")[2]
            for owner, call, parameters in (
                ("web", "web.request", ("method", "url")),
                ("web", "web.search", ("query",)),
                ("web", "web.download", ("url",)),
                ("shell", "shell.new_session", ()),
                ("ShellSessionHandle", "spawn", ("command",)),
                ("ShellInvocationHandle", "get", ()),
                ("agents", "agents.create", ("goal",)),
                ("AgentHandle", "result", ()),
                ("AgentHandle", "send", ("text",)),
            ):
                rows = _owner_rows(capabilities, owner)
                index = next(
                    index
                    for index, row in enumerate(rows)
                    if re.match(rf"\s*(?:await |async def ){re.escape(call)}\(", row)
                )
                signature = rows[index]
                assert re.search(r"\) -> \S", signature), (owner, call)
                for parameter in parameters:
                    assert re.search(rf"\b{parameter}:", signature), (owner, call)
                # The contract has an indented description after its signature.
                assert rows[index + 1].strip(), (owner, call)
                assert len(rows[index + 1]) - len(rows[index + 1].lstrip()) > (
                    len(signature) - len(signature.lstrip())
                )
