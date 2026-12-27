"""A killed Host left work under Handles, and a row the next Host needs is damaged.

A command and a call run when the Host dies, and a second call is in the queue of
the same server. Each end is told by itself if the code that started the work
ended before, and by the settlement of that code if it died with the Host.
"""

from __future__ import annotations

import asyncio
import os
import signal
from multiprocessing.connection import Connection
from pathlib import Path

import psutil
import pytest
from helpers.damaged_rows import captured_refusals, damaged_rows
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_sdk_lane_app import open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.person_at_the_host import AgentScript, Person
from helpers.process_command_lines import command_line
from helpers.queued_inference import configure_local_provider
from mcp.server.fastmcp import FastMCP
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    OPERATION,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_ASK = "Start the long work"
_AGAIN = "Do you read me again?"
_RESTS = "the Agent rests"
_RUNS = "its code runs"
_BROKER = "perdura.infra.process.broker"
# The call in the queue never began, and the Host knows it.
_ENDS = [
    ("mcp.call", "cancelled"),
    ("mcp.call", "outcome_unknown"),
    ("shell.session.spawn", "outcome_unknown"),
]


def _server() -> FastMCP:
    server = FastMCP("lasting", stateless_http=True)

    @server.tool()
    async def lasts() -> None:
        await asyncio.Event().wait()

    @server.tool()
    def answers() -> str:
        return "at once"

    return server


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A command sleeps, and the server is a loopback fixture of this test; nothing is installed.",
)
def _starts_work(url: str, cut: str) -> str:
    return (
        "session = await shell.new_session()\n"
        "job = await session.spawn(['sleep', '600']).handle()\n"
        f"await mcp.register('lasting', {url!r})\n"
        "server = await mcp.connect('lasting')\n"
        "first = await server.call('lasts').handle()\n"
        "second = await server.call('answers').handle()\n"
        "await me.dashboard.send('Started')\n"
        + ("import asyncio\nawait asyncio.Event().wait()" if cut == _RUNS else "")
    )


def _host_with_lasting_work(root: Path, connection: Connection, cut: str) -> None:
    """Hold a Host once the work goes on; say what to kill."""

    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch, AgentScript() as script:
            await configure_local_provider(root, script.port, patch)
            async with running_mcp_fixture(_server()) as url:
                script.when(_ASK, _starts_work(url, cut))
                async with open_lane_host(root) as host:
                    person = Person(host)
                    agent = await person.workspace("Jobs")
                    await person.write(agent, _ASK)
                    await person.allows(agent, "Started")

                    async def is_sent() -> bool | None:
                        # The person reads the message before its call has ended.
                        [run] = await person.code_runs(agent)
                        return (
                            any(
                                (name, outcome) == ("channel.send", "succeeded")
                                for name, outcome, _error in run["calls"]
                            )
                            or None
                        )

                    await person.until(is_sent, "the send to have ended")
                    if cut == _RESTS:
                        await person.rests(agent)
                    [broker] = [
                        process.pid
                        for process in psutil.Process().children(recursive=True)
                        if any(_BROKER in part for part in command_line(process) or ())
                    ]
                    hold_host_at_cut(connection, f"{broker} {agent}".encode())

    asyncio.run(run())


@pytest.mark.parametrize(
    ("cut", "kind"),
    [
        (_RESTS, OPERATION),
        (_RESTS, CODE_RUN_RECORD),
        (_RESTS, CODE_RUN_SETTLEMENT),
        (_RUNS, OPERATION),
        (_RUNS, CODE_RUN_RECORD),
        (_RUNS, CODE_RUN_CLAIM),
    ],
    ids=lambda value: value if isinstance(value, str) else value.name,
)
async def test_every_lost_call_is_told_once_after_the_row_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str, kind
) -> None:
    evidence = await kill_host_at_cut(
        _host_with_lasting_work,
        tmp_path,
        cut,
        kill_first=lambda held: os.kill(int(held.split()[0]), signal.SIGKILL),
    )
    agent = evidence.decode().split()[1]
    waits = captured_refusals(monkeypatch)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        damage = damaged_rows(tmp_path, agent, kind.name)
        await damage.__aenter__()
        async with open_lane_host(tmp_path) as host:
            person = Person(host)

            async def is_stated() -> bool | None:
                return bool(waits) or None

            await person.until(is_stated, "the Host to state the damaged row")
            await person.view(f"/ui-api/v1/contexts/{agent}/state")
            assert script.received_payloads == []

            await damage.__aexit__(None, None, None)
            await person.write(agent, _AGAIN)

            async def is_told() -> bool | None:
                return "outcome_unknown" in script.asked() or None

            await person.until(is_told, "the Agent to be told of the ends")
            await person.rests(agent)
            [run] = await person.code_runs(agent)
            ends = sorted(
                (name, outcome)
                for name, outcome, _error in run["calls"]
                if outcome != "succeeded"
            )
            assert ends == _ENDS
            assert run["status"] == ("succeeded" if cut == _RESTS else "interrupted")
        async with open_lane_host(tmp_path) as host:
            person.host = host
            await person.rests(agent)
        asked = script.asked()
        assert asked.count("call_settled") == (len(_ENDS) if cut == _RESTS else 0)
        if cut == _RUNS:
            # What died with the Host is not told as running.
            assert "still running under its Handle" not in asked
    (stated,) = waits
    assert stated.context_id == agent
    assert f"a stored record it needs is damaged ({kind.name} " in stated.summary
