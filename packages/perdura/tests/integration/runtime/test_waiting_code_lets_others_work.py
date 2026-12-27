"""Code that waits for others leaves its place to them, and takes one to go on.

Every Agent here waits inside running code. Were its place kept, the helper it
waits for, or an Agent of somebody else, would never run.
"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
import yaml
from helpers.delegated_work import DelegatedWorkInference
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person, member
from helpers.queued_inference import (
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    input_text,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.waiting_secret_store import WaitingReads, WaitingStore, reached
from perdura.abi.plugin.security import secret_placeholder
from perdura.infra.config.paths import instance_config_path
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_MARK = 'mark = shell.external(["/usr/bin/true"], justification="Leave a mark.")\n'
_ASKS = _MARK + "await mark\nawait me.dashboard.send('Marked')"
_GOES_ON_SECONDS = 2.0
_KEPT = "waiting-fake-value"
# Code at work until the test lets it go.
_WORKS = (
    "import asyncio\n"
    "await me.dashboard.send('At work')\n"
    "while not (me.agentdir / 'go').exists():\n"
    "    await asyncio.sleep(0.05)\n"
    "await me.dashboard.send('Finished')"
)


def _places(root: Path, number: int) -> None:
    root.mkdir(parents=True, exist_ok=True)
    instance_config_path(root).write_text(
        yaml.safe_dump({"runtime": {"residency": {"max_resident_tasks": number}}}),
        encoding="utf-8",
    )


def _awaits_a_helper(said: str) -> str:
    return (
        "helper = await agents.create('Help')\n"
        f"sent = await helper.send({said!r})\n"
        "await me.dashboard.send('Asked')\n"
        "await sent.response()\n"
    )


class _HeldHelpers(AgentScript):
    """A model that leaves the helpers without an answer until `helpers_go`."""

    def __init__(self) -> None:
        super().__init__()
        self.helpers_go = threading.Event()

    def answer(self, payload: object) -> ScriptedTurn:
        if "Answer " in input_text(payload):
            self.helpers_go.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return super().answer(payload)


async def _status(person: Person, agent: str, *expected: str) -> None:
    """Wait until the Agent's CodeRuns have these statuses, the order aside."""

    wanted = sorted(expected)

    async def read() -> bool | None:
        runs = await person.code_runs(agent)
        return sorted(str(run["status"]) for run in runs) == wanted or None

    await person.until(read, f"code that is {wanted}")


@asynccontextmanager
async def _at_the_host(root: Path) -> AsyncIterator[Person]:
    async with open_lane_host(root) as host:
        yield Person(host)


async def test_helpers_of_helpers_share_two_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _places(tmp_path, 2)
    numbers = range(3)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        for number in numbers:
            script.when(
                f"Begin {number}",
                _awaits_a_helper(f"Pass on {number}")
                + "await me.dashboard.send('Heard')",
            )
            script.when(
                f"Pass on {number}",
                _awaits_a_helper(f"Answer {number}")
                + "await me.get(message_id).reply('passed on')",
            )
            script.when(
                f"Answer {number}", "await me.get(message_id).reply('answered')"
            )
        async with _at_the_host(tmp_path) as person:
            agents = [await person.workspace(f"Agent {number}") for number in numbers]
            for number, agent in enumerate(agents):
                await person.write(agent, f"Begin {number}")
            for agent in agents:
                await person.told(agent, "Heard")


async def test_twenty_agents_await_helpers_in_the_default_places(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    numbers = range(20)
    with _HeldHelpers() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        for number in numbers:
            script.when(
                f"Begin {number:02}",
                _awaits_a_helper(f"Answer {number:02}")
                + "await me.dashboard.send('Heard')",
            )
            script.when(
                f"Answer {number:02}", "await me.get(message_id).reply('answered')"
            )
        try:
            async with _at_the_host(tmp_path) as person:
                agents = [
                    await person.workspace(f"Agent {number}") for number in numbers
                ]
                for number, agent in enumerate(agents):
                    await person.write(agent, f"Begin {number:02}")
                # More Agents wait at once than there are places.
                for agent in agents:
                    await person.told(agent, "Asked")
                script.helpers_go.set()
                for agent in agents:
                    await person.told(agent, "Heard")
        finally:
            script.helpers_go.set()


@pytest.mark.parametrize(
    "asks",
    [
        _ASKS,
        # It works between its question and the wait for the answer.
        _MARK + "await me.dashboard.send('Working')\nawait mark\n"
        "await me.dashboard.send('Marked')",
    ],
    ids=["asks-and-awaits", "works-in-between"],
)
async def test_code_that_awaits_a_card_lets_another_agent_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asks: str
) -> None:
    _places(tmp_path, 1)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when("Leave a mark", asks)
        script.when("Say so", "await me.dashboard.send('It ran')")
        async with _at_the_host(tmp_path) as person:
            asking, other = [await person.workspace(name) for name in ("One", "Two")]
            await person.write(asking, "Leave a mark")
            [card] = await person.asked(asking)
            await person.write(other, "Say so")
            await person.told(other, "It ran")
            await _status(person, asking, "running")
            await person.approve(asking, card)
            await person.told(asking, "Marked")


@pytest.mark.parametrize(
    ("store_type", "uses"),
    [
        (WaitingStore, f"await workspace.secrets.store('API_KEY', {_KEPT!r})\n"),
        (
            WaitingReads,
            "await shell.spawn(['/usr/bin/true'], "
            f"env={{'KEY': {secret_placeholder('OWN_KEY')!r}}})\n",
        ),
    ],
    ids=["write", "read"],
)
async def test_code_that_waits_for_the_secret_store_lets_another_agent_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store_type: type[WaitingStore] | type[WaitingReads],
    uses: str,
) -> None:
    _places(tmp_path, 1)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when("Use the store", uses + "await me.dashboard.send('Answered')")
        script.when("Say so", "await me.dashboard.send('It ran')")
        async with _at_the_host(tmp_path) as person:
            using, other = [await person.workspace(name) for name in ("One", "Two")]
            settings = await person.view(f"/ui-api/v1/contexts/{using}/settings")
            await person.change(
                "PATCH",
                f"/ui-api/v1/contexts/{using}/secrets/OWN_KEY",
                {
                    "expected_revision": settings["revision"],
                    "decision": "bind",
                    "value": _KEPT,
                },
            )
            store = store_type(monkeypatch, _KEPT)
            try:
                await person.write(using, "Use the store")
                await reached(store.asked)
                await person.write(other, "Say so")
                await person.told(other, "It ran")
                await _status(person, using, "running")
            finally:
                store.released.set()
            await person.told(using, "Answered")


async def test_code_that_awaits_a_task_lets_the_worker_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _places(tmp_path, 1)
    tasks = {"count-this": "await item.complete(result=20)"}
    with DelegatedWorkInference(*["Noted."] * 12, tasks=tasks) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.answer_when(
            "Hand it over",
            execute_python_turn(
                "Hand the task to a helper.",
                "helper = await agents.create('Count')\n"
                "item = await helper.delegate('count-' + 'this')\n"
                "await me.dashboard.send(f'Counted {await item}')",
            ),
        )
        async with _at_the_host(tmp_path) as person:
            agent = await person.workspace("Counting")
            await person.write(agent, "Hand it over")
            assert "20" in await person.told(agent, "Counted")


async def test_working_code_keeps_the_place_beside_code_that_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _places(tmp_path, 1)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when("Leave a mark", _ASKS, background=True)
        script.when("Work on", _WORKS, background=True)
        script.when("Say so", "await me.dashboard.send('It ran')")
        async with _at_the_host(tmp_path) as person:
            agent, other = [await person.workspace(name) for name in ("One", "Two")]
            await person.write(agent, "Leave a mark")
            [card] = await person.asked(agent)
            await person.write(agent, "Work on")
            await person.told(agent, "At work")

            await person.write(other, "Say so")
            await _status(person, other, "running")
            # The answer needs no second place, and the other Agent still waits.
            await person.approve(agent, card)
            await person.told(agent, "Marked")
            assert not [
                row
                for row in await person.messages(other)
                if "It ran" in str(row["data"])
            ]
            (context_shared_root(tmp_path, ContextId(agent)) / "go").touch()
            await person.told(agent, "Finished")
            await person.told(other, "It ran")


@pytest.mark.parametrize("ends", ["cancelled", "closed", "restarted"])
@pytest.mark.parametrize("queued", [False, True], ids=["unanswered", "queued"])
async def test_waiting_code_ends_while_others_keep_the_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: str, queued: bool
) -> None:
    _places(tmp_path, 1)
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        # A lock cannot be saved: only the process that made it has it.
        script.when("Get ready", "import threading\nlock = threading.Lock()")
        script.when("Leave a mark", _ASKS)
        script.when("Work on", _WORKS)
        script.when(
            "Say so", "with lock:\n    await me.dashboard.send('The same process')"
        )
        script.when("Speak up", "await me.dashboard.send('It ran')")
        async with _at_the_host(tmp_path) as person:
            waiting, working = [await person.workspace(name) for name in ("One", "Two")]
            await person.write(waiting, "Get ready")
            await _status(person, waiting, "succeeded")
            await person.rests(waiting)
            await person.write(waiting, "Leave a mark")
            [card] = await person.asked(waiting)
            await person.write(working, "Work on")
            await person.told(working, "At work")
            if queued:
                await person.approve(waiting, card)

                async def answered() -> bool | None:
                    [run] = [
                        run
                        for run in await person.code_runs(waiting)
                        if run["status"] != "succeeded"
                    ]
                    return "'succeeded'" in str(run["calls"]) or None

                await person.until(answered, "the answer to the call")
                # Nothing tells that code does not go on: let it have the time.
                await anyio.sleep(_GOES_ON_SECONDS)
                assert not [
                    row
                    for row in await person.messages(waiting)
                    if "Marked" in str(member(row, "data").get("text"))
                ]
                await _status(person, waiting, "succeeded", "running")
            if ends == "cancelled":
                state = await person.view(f"/ui-api/v1/contexts/{waiting}/state")
                await person.change(
                    "POST",
                    f"/ui-api/v1/contexts/{waiting}:cancel",
                    {"expected_revision": state["control_revision"]},
                )
                await _status(person, waiting, "succeeded", "cancelled")
            elif ends == "closed":
                state = await person.view(f"/api/v1/workspaces/{waiting}/lifecycle")
                await person.change(
                    "POST",
                    f"/api/v1/workspaces/{waiting}:archive",
                    {"expected_revision": state["revision"]},
                )

                async def archived() -> bool | None:
                    read = await person.view(f"/api/v1/workspaces/{waiting}/lifecycle")
                    return read["lifecycle"] == "closed" or None

                await person.until(archived, "the closed Agent")
            if ends != "restarted":
                await _status(person, working, "running")
                (context_shared_root(tmp_path, ContextId(working)) / "go").touch()
                await person.told(working, "Finished")
            if ends == "cancelled":
                # The code ended by itself, and not with its process.
                await person.write(waiting, "Say so")
                await person.told(waiting, "The same process")
        if ends == "closed":
            return
        async with _at_the_host(tmp_path) as person:
            await person.write(waiting, "Speak up")
            await person.told(waiting, "It ran")
