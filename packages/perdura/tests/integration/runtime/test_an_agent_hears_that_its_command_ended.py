"""An Agent that starts a command and rests is told once when the command ends.

Each test runs a real command on a real Host. The command goes on until the test
opens a gate, so the code that started it has always ended before.
"""

from __future__ import annotations

import asyncio
import os
import signal
from multiprocessing.connection import Connection
from pathlib import Path

import psutil
import pytest
from helpers.context_view import view_context
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.process_command_lines import command_line
from helpers.queued_inference import configure_local_provider
from perdura.kernel.context.context_tail import settlement_text
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_ASK = "Start the long job"
_BROKER = "perdura.infra.process.broker"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The command waits for a file in the Agent's own folder; nothing is installed.",
)
def _start(exit_code: int = 0, then: str = "") -> str:
    """Start a command that ends once its gate is there, and rest."""

    waits = (
        'while [ ! -e "$1" ]; do sleep 0.1; done; '
        f"echo gate-was-opened; exit {exit_code}"
    )
    return (
        "from pathlib import Path\n"
        "gate = Path(me.workspace) / 'gate'\n"
        "session = await shell.new_session()\n"
        f"job = await session.spawn(['sh', '-c', {waits!r}, 'job', str(gate)]).handle()\n"
        f"{then}"
        "await me.dashboard.send(f'Gate {gate}')\n"
    )


def _tellings(script: AgentScript) -> list[str]:
    """The requests that gave the model the end of a call as an input."""

    return [
        shown
        for payload in script.received_payloads
        if "call_settled" in (shown := str(payload))
    ]


async def _is_told(person: Person, script: AgentScript, *said: str) -> None:
    async def told() -> bool | None:
        return bool(_tellings(script)) or None

    await person.until(told, "the Agent to be told of the end")
    [telling] = _tellings(script)
    for part in ("shell.spawn", *said):
        assert part in telling


async def _started(person: Person, agent: str) -> Path:
    """The gate of the command, once its code has ended and the Agent rests."""

    await person.write(agent, _ASK)
    gate = Path((await person.told(agent, "Gate ")).removeprefix("Gate "))
    await person.rests(agent)
    [run] = await person.code_runs(agent)
    assert run["status"] == "succeeded"
    return gate


async def _command_ends(person: Person, agent: str, number: int = 1) -> None:
    async def ended() -> bool | None:
        over = [
            outcome
            for run in await person.code_runs(agent)
            for name, outcome, _error in run["calls"]
            if name == "shell.session.spawn" and outcome is not None
        ]
        return len(over) >= number or None

    await person.until(ended, "the end of the command")


@pytest.mark.parametrize("exit_code", [0, 3], ids=["well", "badly"])
async def test_the_end_of_a_command_wakes_the_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _start(exit_code))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            gate = await _started(person, agent)
            assert _tellings(script) == []
            given = await _inputs_given(person, agent)
            gate.touch()
            await _is_told(
                person, script, "gate-was-opened", "exit_code", str(exit_code)
            )
            await _rests_after(person, agent, given + 1)
        async with open_lane_host(tmp_path) as host:
            person.host = host
            await person.rests(agent)
            assert len(_tellings(script)) == 1


async def test_a_command_its_limit_ended_after_its_code_is_told_once_as_one_that_ran(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seconds = 5
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            _ASK,
            "session = await shell.new_session()\n"
            "job = await session.spawn(['sh', '-c', 'echo begun; sleep 600'], "
            f"timeout={seconds}).handle()\n",
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, _ASK)
            await _is_told(person, script, "begun", f"stopped after {seconds} seconds")
            await person.rests(agent)
            view = await view_context(
                host_server_state(host.app).services.runtime, ContextId(agent)
            )
            [settled] = view.code_run_ends
            assert "shell.session.spawn: still running under its Handle" in (
                settlement_text(settled)
            )
        async with open_lane_host(tmp_path) as host:
            person.host = host
            await person.rests(agent)
        [telling] = _tellings(script)
        assert '"outcome": "timed_out"' in telling
        assert '"certainty": "may_have_run"' in telling
        assert "may or may not have taken effect" in telling


async def test_several_ends_are_told_together(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = "job = await session.spawn(['echo', 'second-one']).handle()\n"
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        # The second command waits in the same session for the first one.
        script.when(_ASK, _start(then=second))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            gate = await _started(person, agent)
            await _pause(person, agent, "pause")
            gate.touch()
            await _command_ends(person, agent, 2)
            await _pause(person, agent, "resume")
            await _is_told(person, script, "gate-was-opened", "second-one")
            await person.rests(agent)


async def _pause(person: Person, agent: str, action: str) -> None:
    path = f"/ui-api/v1/contexts/{agent}"
    revision = (await person.view(f"{path}/state"))["control_revision"]
    await person.change("POST", f"{path}:{action}", {"expected_revision": revision})


async def test_an_end_is_told_after_a_restart_in_between(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _start())
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            gate = await _started(person, agent)
            await _pause(person, agent, "pause")
            gate.touch()
            await _command_ends(person, agent)
            assert _tellings(script) == []
        async with open_lane_host(tmp_path) as host:
            person.host = host
            await _pause(person, agent, "resume")
            await _is_told(person, script, "gate-was-opened")
            await person.rests(agent)


async def test_a_command_the_host_stopped_is_told_by_the_next_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _start())
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await _started(person, agent)
        async with open_lane_host(tmp_path) as host:
            person.host = host
            await _is_told(person, script, "outcome_unknown")
            await person.rests(agent)


def _host_with_a_running_command(root: Path, connection: Connection, cut: str) -> None:
    """Hold a Host whose Agent rests beside its command; say what to kill."""

    del cut

    async def run() -> None:
        with pytest.MonkeyPatch.context() as patch, AgentScript() as script:
            await configure_local_provider(root, script.port, patch)
            script.when(_ASK, _start())
            async with open_lane_host(root) as host:
                person = Person(host)
                agent = await person.workspace("Jobs")
                gate = await _started(person, agent)
                [broker] = [
                    process.pid
                    for process in psutil.Process().children(recursive=True)
                    if any(_BROKER in part for part in command_line(process) or ())
                ]
                hold_host_at_cut(connection, f"{broker} {agent} {gate}".encode())

    asyncio.run(run())


async def test_a_command_lost_with_its_host_and_broker_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = await kill_host_at_cut(
        _host_with_a_running_command,
        tmp_path,
        "resting",
        kill_first=lambda held: os.kill(int(held.split()[0]), signal.SIGKILL),
    )
    # Not every system ends a command whose Host and broker are both gone.
    _broker, agent, gate = evidence.decode().split(" ", 2)
    Path(gate).touch()
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        for _ in range(2):
            async with open_lane_host(tmp_path) as host:
                person = Person(host)
                await _is_told(person, script, "outcome_unknown")
                await person.rests(agent)


@pytest.mark.parametrize("begins", ["before", "after"])
async def test_later_code_that_reads_the_result_takes_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, begins: str
) -> None:
    """The waiting code reports the result; nothing else tells of the end."""

    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _start())
        script.when(
            "Look at the job",
            "import asyncio\n"
            "await me.dashboard.send('Looking')\n"
            f"while {begins == 'after'} and (await job.state())['outcome'] is None:\n"
            "    await asyncio.sleep(0.05)\n"
            "await me.dashboard.send('Read ' + (await job)['stdout'])",
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            gate = await _started(person, agent)
            await person.write(agent, "Look at the job")
            await person.told(agent, "Looking")
            gate.touch()
            assert "gate-was-opened" in await person.told(agent, "Read ")
            await person.rests(agent)
            assert _tellings(script) == []


async def test_a_declared_wait_and_the_end_wake_the_agent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declares = (
        "item = await work.create('Follow the job')\n"
        "await item.update(waiting_for=job)\n"
    )
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _start(then=declares))
        script.when("call_settled", "await item.complete(result='It ended.')")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            gate = await _started(person, agent)
            before = await _inferences(person, agent)
            gate.touch()
            await _command_ends(person, agent)

            async def followed() -> bool | None:
                runs = await person.code_runs(agent)
                return (len(runs) == 2 and runs[-1]["status"] == "succeeded") or None

            await person.until(followed, "the item to be completed", context=agent)
            await person.rests(agent)
            assert await _inferences(person, agent) == before + 1


async def _inferences(person: Person, agent: str) -> int:
    page = await person.view(f"/ui-api/v1/contexts/{agent}/inferences")
    rows = page["items"]
    assert isinstance(rows, list)
    return len(rows)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Each command waits for a file in the Agent's own folder; nothing is installed.",
)
def _start_beside_open_work(number: int, does: str) -> str:
    waits = f"while [ ! -e gate-{number} ]; do sleep 0.1; done; echo ended-{number}"
    return (
        f"{does}\n"
        "session = await shell.new_session()\n"
        f"job = await session.spawn(['sh', '-c', {waits!r}]).handle()\n"
    )


@pytest.mark.parametrize("writes", ["nothing", "progress"])
async def test_an_agent_is_reminded_once_of_work_it_goes_on_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: str
) -> None:
    """Five commands, one after another, beside one WorkItem that stays open."""

    commands = 5
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            _ASK,
            _start_beside_open_work(1, "item = await work.create('Watch the jobs')")
            + "await me.dashboard.send(f'Folder {me.workspace}')",
        )
        for number in range(1, commands):
            does = (
                f"await item.update(progress='{number} done')"
                if writes == "progress"
                else ""
            )
            script.when(f"ended-{number}", _start_beside_open_work(number + 1, does))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, _ASK)
            own = Path((await person.told(agent, "Folder ")).removeprefix("Folder "))
            # What the person asked for, and one reminder of the open work.
            given = 2
            await _rests_after(person, agent, given)
            for number in range(1, commands + 1):
                (own / f"gate-{number}").touch()
                await _command_ends(person, agent, number)
                await _rests_after(person, agent, given + number)


async def test_work_an_agent_was_reminded_of_stays_in_sight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the one reminder the person and every next request still see it."""

    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, "await work.create('Watch the ' + 'jobs')")
        script.when("What time is it?", "await me.dashboard.send('It is noon')")
        script.when("And now?", "await me.dashboard.send('It is one')")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, _ASK)
            # What the person asked for, and the one reminder.
            await _rests_after(person, agent, 2)
            await person.write(agent, "What time is it?")
            await person.told(agent, "It is noon")
            await _rests_after(person, agent, 3)
            before = len(script.received_payloads)
            await person.write(agent, "And now?")
            await person.told(agent, "It is one")
            await _rests_after(person, agent, 4)
            progress = await person.view(f"/ui-api/v1/contexts/{agent}/progress")
            [item] = progress["work_items"]
            assert (item["goal"], item["phase"]) == ("Watch the jobs", "active")
            listed = f"{item['work_item_id']} [active] Watch the jobs"
            for payload in script.received_payloads[before:]:
                assert listed in str(payload)


async def test_a_message_that_comes_during_a_reminder_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The turn of a reminder takes nothing that comes while it runs."""

    waits = (
        "import asyncio\n"
        "from pathlib import Path\n"
        "await me.dashboard.send(f'Folder {me.workspace}')\n"
        "while not (Path(me.workspace) / 'gate').exists():\n"
        "    await asyncio.sleep(0.1)\n"
    )
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, "await work.create('Watch the jobs')")
        script.when("work.idle_reminded", waits)
        script.when("What time is it?", "await me.dashboard.send('It is noon')")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, _ASK)
            own = Path((await person.told(agent, "Folder ")).removeprefix("Folder "))
            asked = await person.write(agent, "What time is it?")
            # The message ends the wait for the code, which still runs.
            await person.told(agent, "It is noon")
            (own / "gate").touch()
            # The fourth input is the end of that code.
            await _rests_after(person, agent, 4)
            view = await view_context(
                host_server_state(host.app).services.runtime, ContextId(agent)
            )
            _asked, _reminder, answer, _ended = view.inferences
            assert (answer.request_message_id, answer.additional_input_ids) == (
                asked,
                (),
            )


async def _inputs_given(person: Person, agent: str) -> int:
    """How many inputs the Agent's inferences began with, whatever they say."""

    view = await view_context(
        host_server_state(person.host.app).services.runtime, ContextId(agent)
    )
    return sum(1 + len(item.additional_input_ids) for item in view.inferences)


async def _rests_after(person: Person, agent: str, inputs: int) -> None:
    """The Agent was given exactly that many inputs, and rests."""

    async def given() -> bool | None:
        return (await _inputs_given(person, agent) >= inputs) or None

    await person.until(given, f"the Agent to be given {inputs} inputs")
    await person.rests(agent)
    assert await _inputs_given(person, agent) == inputs


async def test_what_the_agent_stops_is_not_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _start())
        script.when(
            "Stop the job",
            "await job.cancel()\n"
            "await me.dashboard.send('Stopped ' + (await job.state())['outcome'])",
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await _started(person, agent)
            await person.write(agent, "Stop the job")
            assert await person.told(agent, "Stopped ") == "Stopped cancelled"
            await person.rests(agent)
            assert _tellings(script) == []


@pytest.mark.parametrize(
    ("notify", "ends", "settlement_told", "end_told"),
    [
        ("on_failure", "exit 0", False, False),
        ("on_failure", "timeout", False, True),
        ("always", "exit 0", True, True),
        ("always", "timeout", True, True),
    ],
)
async def test_the_end_of_a_firings_command_follows_its_subscription(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notify: str,
    ends: str,
    settlement_told: bool,
    end_told: bool,
) -> None:
    """The firing starts the command and ends well while the command runs."""

    limit = 15 if ends == "timeout" else 600
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            _ASK,
            "from pathlib import Path\n"
            "import asyncio\n"
            "gate = Path(me.workspace) / 'gate'\n"
            "async def fired(event):\n"
            "    while not gate.with_name('go').exists():\n"
            "        await asyncio.sleep(0.1)\n"
            "    session = await shell.new_session()\n"
            "    waits = 'while [ ! -e \"$1\" ]; do sleep 0.1; done'\n"
            "    await session.spawn(['sh', '-c', waits, 'job', str(gate)],"
            f" timeout={limit}).handle()\n"
            "await events.subscribe(events.source.timer.after(1), fired,"
            f" notify={notify!r})\n"
            "await me.dashboard.send(f'Gate {gate}')",
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, _ASK)
            gate = Path((await person.told(agent, "Gate ")).removeprefix("Gate "))
            await person.rests(agent)
            given = await _inputs_given(person, agent)
            gate.with_name("go").touch()

            async def fired_code_ended() -> bool | None:
                runs = await person.code_runs(agent)
                return (len(runs) == 2 and runs[-1]["status"] == "succeeded") or None

            await person.until(fired_code_ended, "the end of the firing")
            [_, firing] = await person.code_runs(agent)
            [spawned] = [
                call for call in firing["calls"] if call[0] == "shell.session.spawn"
            ]
            assert spawned[1] is None, "the command must outlive the firing"
            if ends != "timeout":
                gate.touch()
            await _command_ends(person, agent)
            await _rests_after(person, agent, given + settlement_told + end_told)
            assert len(_tellings(script)) == int(end_told)


async def test_a_resting_agent_is_not_told_of_what_a_person_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _start())
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            gate = await _started(person, agent)
            await _pause(person, agent, "cancel")
            gate.touch()
            await _command_ends(person, agent)
            await person.rests(agent)
            assert _tellings(script) == []
