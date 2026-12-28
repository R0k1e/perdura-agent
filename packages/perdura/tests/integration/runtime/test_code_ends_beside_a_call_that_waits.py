"""Code ends with its own lines; a call it left with a person stays with its card.

Each test runs real code on a real Host and asks a person for a command.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person, member
from helpers.queued_inference import configure_local_provider
from helpers.sandbox_killing_inference import kill_the_sandbox, write_runtime_overlay
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.events import EventSubscriptionStatus
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_ASK = "Leave a mark"
_ENDINGS = {
    "gives up": (
        "import asyncio\n"
        "try:\n"
        "    async with asyncio.timeout(1):\n"
        "        await mark\n"
        "except TimeoutError:\n"
        "    ended = 'gave up'\n"
    ),
    # The call reaches the Host only after the last line.
    "never awaits": "ended = 'did not wait'\n",
    "fails": "raise ValueError('not now')\n",
}


@pytest.fixture
def folder() -> Iterator[Path]:
    # Host files must not live in the Task's private IPC or /tmp views.
    with tempfile.TemporaryDirectory(
        prefix="perdura-code-end-", dir="/var/tmp"
    ) as directory:
        yield Path(directory).resolve()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="mktemp creates one empty file in the test's own folder; nothing is installed.",
)
def _leave_a_mark(folder: Path, ending: str) -> str:
    return (
        'mark = shell.external(["/usr/bin/mktemp", "ran.XXXXXX"],'
        f' justification="Leave a mark.", cwd={str(folder)!r})\n'
        f"{_ENDINGS[ending]}"
        "ended"
    )


def _asker(card: Json) -> object:
    return member(member(card, "data"), "lifecycle").get("asker")


async def _ended(person: Person, agent: str, number: int = 1) -> Json:
    """The code that ran, once `number` CodeRuns ended."""

    async def read() -> Json | None:
        runs = await person.code_runs(agent)
        over = [run for run in runs if run["status"] not in {"running", "queued"}]
        return over[-1] if len(over) >= number else None

    return await person.until(read, f"the end of code {number}")


async def _command_ended(
    person: Person, agent: str, call: str = "shell.external"
) -> str:
    async def read() -> str | None:
        for run in await person.code_runs(agent):
            for name, outcome, _error in run["calls"]:
                if name == call and outcome is not None:
                    return str(outcome)
        return None

    return await person.until(read, f"{call} to end")


@pytest.mark.parametrize("background", [False, True], ids=["window", "background"])
@pytest.mark.parametrize("ending", list(_ENDINGS))
async def test_code_ends_while_a_person_has_not_decided(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: Path,
    ending: str,
    background: bool,
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _leave_a_mark(folder, ending), background=background)
        script.when(
            "Look again",
            "await me.dashboard.send(repr(mark))",
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.personal()
            await person.write(agent, _ASK)
            [card] = await person.asked(agent)
            ended = await _ended(person, agent)
            assert ended["status"] == ("failed" if ending == "fails" else "succeeded")
            await person.rests(agent)
            [still] = await person.cards(agent)
            assert still["message_id"] == card["message_id"]
            assert _asker(still) == "code_ended"
            assert list(folder.iterdir()) == []

            await person.write(agent, "Look again")
            seen = await person.told(agent, "<Shell")
            assert seen.endswith(" waits for an approval>")
            # Its call has not failed, so the model is told of no failure.
            assert "ended before a decision" not in script.asked()

            await person.approve(agent, card)
            assert await _command_ended(person, agent) == "succeeded"
            [mark] = folder.iterdir()
            await person.until(
                lambda: _shown(script, mark.name), "the Agent to read what it printed"
            )
            await person.rests(agent)
            assert list(folder.iterdir()) == [mark]


async def _shown(script: AgentScript, text: str) -> bool | None:
    return text in script.asked() or None


@pytest.mark.parametrize("decision", ["approve", "deny"])
async def test_the_call_waits_on_across_a_restart_of_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: Path, decision: str
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _leave_a_mark(folder, "never awaits"))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.personal()
            await person.write(agent, _ASK)
            await person.asked(agent)
            assert (await _ended(person, agent))["status"] == "succeeded"
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            [card] = await person.asked(agent)
            await person.approve(agent, card, decision)
            outcome = await _command_ended(person, agent)
            assert outcome == ("succeeded" if decision == "approve" else "failed")
            # A refusal is an end like any other: the Agent is told, once.
            await person.until(
                lambda: _shown(script, "call_settled"), "the Agent to hear of the end"
            )
            await person.rests(agent)
            assert _tellings(script) == 1
            assert len(list(folder.iterdir())) == (decision == "approve")


async def test_a_setting_allowed_after_a_restart_of_the_host_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = "instance.settings.write"
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(
            _ASK,
            "import asyncio\n"
            f"mark = {write}('temperature', 0.5)\n{_ENDINGS['gives up']}ended",
        )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.personal()
            await person.write(agent, _ASK)
            await person.asked(agent)
            assert (await _ended(person, agent))["status"] == "succeeded"
        async with open_lane_host(tmp_path) as host:
            person.host = host
            [card] = await person.asked(agent)
            told = script.asked().count("call_settled")
            await person.approve(agent, card)
            assert await _command_ended(person, agent, write) == "succeeded"
            await person.until(
                lambda: _told_more(script, told), "the Agent to hear of the setting"
            )
            assert (
                host_server_state(host.app).services.runtime.state.settings.temperature
                == 0.5
            )


def _tellings(script: AgentScript) -> int:
    return sum("call_settled" in str(item) for item in script.received_payloads)


async def _told_more(script: AgentScript, before: int) -> bool | None:
    return script.asked().count("call_settled") > before or None


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program writes one text file in the test's own folder; nothing is installed.",
)
def _write_a_file(path: Path, ending: str) -> str:
    write = f"Path({str(path)!r}).write_text('x')\n"
    if ending == "restart":
        return f"from pathlib import Path\n{write}"
    return (
        "import asyncio\nfrom pathlib import Path\ntry:\n"
        f"    async with asyncio.timeout(1):\n        {write}"
        "except TimeoutError:\n    ended = 'gave up'\nended"
    )


_WITHDRAWN = "only this code could use it"


@pytest.mark.parametrize("ending", ["gives up", "restart"])
async def test_a_call_that_needs_its_code_ends_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: Path, ending: str
) -> None:
    """The bytes are in the code: a later approval could only leave an empty file."""

    path = folder / "note.txt"
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _write_a_file(path, ending))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.personal()
            await person.write(agent, _ASK)
            if ending == "gives up":
                assert (await _ended(person, agent))["status"] == "succeeded"
                await _withdrawn(person, script, agent)
                shown = json.dumps(script.received_payloads[-1])
                assert shown.count(_WITHDRAWN) == 1
            else:
                await person.asked(agent)
        if ending == "restart":
            async with open_lane_host(tmp_path) as host:
                person.host = host
                assert (await _ended(person, agent))["status"] == "interrupted"
                await _withdrawn(person, script, agent)
        assert list(folder.iterdir()) == []


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A command waits for a file in the Agent's own folder; mktemp creates one empty file in the test's own folder.",
)
def _runs_one_and_asks_for_one(folder: Path, asks: str) -> str:
    """A firing that leaves a command running and then waits for a person."""

    waits = "while [ ! -e gate ]; do sleep 0.1; done"
    asked = (
        f'await shell.external(["/usr/bin/mktemp", "ran.XXXXXX"],'
        f' justification="Leave a mark.", cwd={str(folder)!r})'
        if asks == "outlives its code"
        else f"Path({str(folder / 'note.txt')!r}).write_text('x')"
    )
    return (
        "from pathlib import Path\n"
        "async def fired(event):\n"
        "    session = await shell.new_session()\n"
        f"    await session.spawn(['sh', '-c', {waits!r}]).handle()\n"
        f"    {asked}\n"
        "await events.subscribe(events.source.timer.after(1), fired)\n"
        "await me.dashboard.send(f'Folder {me.workspace}')"
    )


@pytest.mark.parametrize("asks", ["outlives its code", "needs its code"])
async def test_a_crash_of_the_code_leaves_no_card_that_nobody_can_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: Path, asks: str
) -> None:
    """The process dies: a command runs on, and a second call waits for a person."""

    with AgentScript() as script:
        write_runtime_overlay(tmp_path, {})
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _runs_one_and_asks_for_one(folder, asks))
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.workspace("Jobs")
            await person.write(agent, _ASK)
            own = Path((await person.told(agent, "Folder ")).removeprefix("Folder "))
            [card] = await person.asked(agent)
            await person.rests(agent)
            requests = len(script.received_payloads)

            kill_the_sandbox()
            crashed = await _ended(person, agent, 2)
            assert crashed["status"] == "interrupted"
            # The crash is the failure of this firing, and is told once.
            await person.until(
                lambda: _more_requests(script, requests), "the Agent to be told"
            )
            await person.rests(agent)
            assert len(script.received_payloads) == requests + 1
            outcomes = {name: outcome for name, outcome, _ in crashed["calls"]}
            assert outcomes["shell.session.spawn"] is None
            view = await view_context(
                host_server_state(host.app).services.runtime, ContextId(agent)
            )
            [subscription] = view.agent_subscriptions
            assert subscription.status is not EventSubscriptionStatus.PAUSED

            if asks == "outlives its code":
                [still] = await person.cards(agent)
                assert _asker(still) == "code_ended"
                await person.approve(agent, card)
                assert await _command_ended(person, agent) == "succeeded"
                assert len(list(folder.iterdir())) == 1
            else:
                (write,) = (
                    op for op in view.operations if op.request.name == "file.python_io"
                )
                assert write.authorization is not None
                assert write.authorization.request_message_ids == (card["message_id"],)
                assert write.outcome is OperationOutcome.CANCELLED
                await _refuses_an_approval(person, agent, "code_ended")
                assert list(folder.iterdir()) == []
            (own / "gate").touch()
            ended = await _command_ended(person, agent, "shell.session.spawn")
            assert ended == "succeeded"
            # Both ended well, which a subscription does not tell by default.
            await person.rests(agent)
            assert len(script.received_payloads) == requests + 1


async def _more_requests(script: AgentScript, before: int) -> bool | None:
    return len(script.received_payloads) > before or None


async def test_a_call_ended_by_a_persons_cancel_is_not_asked_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: Path
) -> None:
    """The person's cancel is the reason: the model is not told to ask again."""

    path = folder / "note.txt"
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, _write_a_file(path, "restart"))
        script.when("Look again", "'looked'")
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.personal()
            await person.write(agent, _ASK)
            await person.asked(agent)
            path_of_agent = f"/ui-api/v1/contexts/{agent}"
            view = await person.view(f"{path_of_agent}/state")
            await person.change(
                "POST",
                f"{path_of_agent}:cancel",
                {"expected_revision": view["control_revision"]},
            )
            assert (await _ended(person, agent))["status"] == "cancelled"
            await _refuses_an_approval(person, agent, "code_ended")

            await person.write(agent, "Look again")
            await _ended(person, agent, 2)
            await person.rests(agent)
            assert _WITHDRAWN not in script.asked()
            assert "call_settled" not in script.asked()
        assert list(folder.iterdir()) == []


async def _withdrawn(person: Person, script: AgentScript, agent: str) -> None:
    """The model read why, once, and nobody can answer the card any more."""

    reason = _WITHDRAWN
    await person.until(lambda: _shown(script, reason), "the Agent to read the reason")
    await person.rests(agent)
    # The end of the code is what says it; no input of its own repeats it.
    assert "call_settled" not in script.asked()
    await _refuses_an_approval(person, agent, "code_ended")


_TAKE_BACK = (
    "before = await mark.state()\n"
    "first = await mark.cancel()\n"
    "after = await mark.state()\n"
    "again = await mark.cancel()\n"
    "await me.dashboard.send(' '.join(['Told', str(before['outcome']),"
    " str(before['waits_for_approval']), first['status'], after['outcome'],"
    " again['status']]))"
)
_TOLD = "Told None True cancelled cancelled already_ended"


@pytest.mark.parametrize("later", ["same-code", "later-code", "restart"])
async def test_the_agent_takes_back_a_call_that_waits_for_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: Path, later: str
) -> None:
    leave = _leave_a_mark(folder, "never awaits")
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        script.when(_ASK, f"{leave}\n{_TAKE_BACK}" if later == "same-code" else leave)
        script.when("Take it back", _TAKE_BACK)
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            agent = await person.personal()
            await person.write(agent, _ASK)
            if later != "same-code":
                await person.asked(agent)
                await _ended(person, agent)
                await person.rests(agent)
            if later == "later-code":
                await person.write(agent, "Take it back")
            if later != "restart":
                await _taken_back(person, script, agent, folder)
        if later == "restart":
            async with open_lane_host(tmp_path) as host:
                person.host = host
                await person.asked(agent)
                await person.write(agent, "Take it back")
                await _taken_back(person, script, agent, folder)


async def _taken_back(
    person: Person, script: AgentScript, agent: str, folder: Path
) -> None:
    """The Agent read both states, and a late approval of the card runs nothing."""

    assert await person.told(agent, "Told") == _TOLD
    await person.rests(agent)
    await _refuses_an_approval(person, agent, "taken_back")
    assert list(folder.iterdir()) == []
    # The Agent ended the call itself, so nothing tells it of the end.
    assert "call_settled" not in script.asked()


async def _refuses_an_approval(person: Person, agent: str, asker: str) -> None:
    assert await person.cards(agent) == []
    [card] = [
        row
        for row in await person.messages(agent)
        if member(row, "data")["kind"] == "interaction_request"
    ]
    assert _asker(card) == asker
    refused = await person.send(
        "POST",
        f"/ui-api/v1/contexts/{agent}/channels/messages/respond",
        {
            "channel_id": card["channel"],
            "reply_to_message_id": card["message_id"],
            "response": {"intent": "approval", "decision": "approve"},
        },
    )
    assert refused.status_code == 409, refused.text
    await person.rests(agent)
