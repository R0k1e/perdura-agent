"""Code ends with its own lines; a call it left with a person stays with its card.

Each test runs real code on a real Host and asks a person for a command.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person, member
from helpers.queued_inference import configure_local_provider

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


async def _ended(person: Person, agent: str, number: int = 1) -> Json:
    """The code that ran, once `number` CodeRuns ended."""

    async def read() -> Json | None:
        runs = await person.code_runs(agent)
        over = [run for run in runs if run["status"] not in {"running", "queued"}]
        return over[-1] if len(over) >= number else None

    return await person.until(read, f"the end of code {number}")


async def _command_ended(person: Person, agent: str) -> str:
    async def read() -> str | None:
        for run in await person.code_runs(agent):
            for name, outcome, _error in run["calls"]:
                if name == "shell.external" and outcome is not None:
                    return str(outcome)
        return None

    return await person.until(read, "the command to end")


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
            await person.rests(agent)
            assert len(list(folder.iterdir())) == (decision == "approve")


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
    assert await person.cards(agent) == []
    [card] = [
        row
        for row in await person.messages(agent)
        if member(row, "data")["kind"] == "interaction_request"
    ]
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
    assert list(folder.iterdir()) == []
    # The Agent ended the call itself, so nothing tells it of the end.
    assert "call_settled" not in script.asked()
