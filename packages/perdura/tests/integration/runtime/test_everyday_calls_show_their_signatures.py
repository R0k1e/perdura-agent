"""The first requests of an Agent receive directly usable everyday call contracts."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.queued_inference import (
    execute_python_turn,
    instructed_with,
    return_expression,
)
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)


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
async def test_the_first_requests_show_everyday_signatures(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Delegate the value.",
            'child = await agents.create("Tell the parent 7.")\n'
            + return_expression("7"),
        ),
        # The child answers its opening, however late it is asked.
        "Ready.",
    )
    async with scripted_agent_host(
        store_root=module_temp_root / "instance",
        monkeypatch=monkeypatch,
        responses=turns,
    ) as (client, inference):
        report = await execute_agent_program(client, "Delegate and return 7.")
        assert report.output == 7
        # The first request and the one after the code.
        first_steps = [
            payload
            for payload in inference.received_payloads
            if instructed_with(payload, "Delegate and return 7.")
        ]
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
                ("shell", "shell.spawn", ("command",)),
                ("shell", "shell.new_session", ()),
                ("agents", "agents.create", ("instructions",)),
                ("AgentHandle", "send", ("text",)),
            ):
                rows = _owner_rows(capabilities, owner)
                index = next(
                    index
                    for index, row in enumerate(rows)
                    if re.match(
                        rf"\s*(?:await |async def |def )?{re.escape(call)}\(", row
                    )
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
