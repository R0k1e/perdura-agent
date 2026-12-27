"""A question of the Agent stays with the person when the Host stops.

Code waits for the answer to a card, and the Host is stopped or killed. After
the start the card is still open. The person answers it, and the Agent, whose
code was interrupted, reads the answer beside what the card had asked. A second
answer is refused.
"""

from __future__ import annotations

import json
from multiprocessing.connection import Connection
from pathlib import Path

import anyio
import pytest
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_sdk_lane_app import open_lane_host
from helpers.person_at_the_host import AgentScript, Json, Person, member
from helpers.queued_inference import (
    configure_local_provider,
    input_text,
    request_text,
)

pytestmark = pytest.mark.anyio

# The Plugin binding of the chat service, which no Agent holds from the start.
_ASKED = (
    "[{'reason': 'Send it by Telegram', 'requirements': [{'object': "
    "{'kind': 'plugin_binding', 'instance_id': 'local', "
    "'context_id': me.context_id, 'package_name': 'telegram'}, "
    "'level': 'read_write'}]}]"
)
# What the code asks, and what the person says to it.
_QUESTIONS: dict[str, tuple[str, Json]] = {
    "confirmation": (
        "request_confirmation('Ship the order?')",
        {"confirmed": True},
    ),
    "input": (
        "request_input('Which harbour?', ['harbour'])",
        {"answers": [{"field_key": "harbour", "value": "Trieste"}]},
    ),
    "choice": (
        "request_choice('Which coast?', ['north', 'south'])",
        {"selected_value": "south"},
    ),
    "choices": (
        "request_choices('Which routes?', ['sea', 'rail'])",
        {"selected_values": ["rail"]},
    ),
    "secret": (
        "request_secret('Carrier key', ['carrier_key'])",
        {"answers": [{"field_key": "carrier_key", "value": "made-up"}]},
    ),
    "permission": (f"request_approval({_ASKED})", {"decision": "approve"}),
}


async def _ask_everything(person: Person, agents: dict[str, str]) -> None:
    for name in _QUESTIONS:
        agent = await person.workspace(name)
        agents[name] = agent
        await person.write(agent, f"Begin {name}.")
    for agent in agents.values():
        await person.asked(agent)


def _host_that_is_killed(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        async with open_lane_host(root) as host:
            agents: dict[str, str] = {}
            await _ask_everything(Person(host), agents)
            hold_host_at_cut(connection, json.dumps(agents).encode())

    anyio.run(run)


async def _answer(person: Person, agent: str, card: Json, said: Json) -> int:
    intent = member(member(card, "data"), "request")["intent"]
    body: Json = {
        "channel_id": card["channel"],
        "reply_to_message_id": card["message_id"],
    }
    way = "respond"
    if intent == "collect_secret":
        way, body = "respond-secret", {**body, **said, "scope": "context"}
    else:
        body["response"] = {"intent": intent, **said}
    sent = await person.send(
        "POST", f"/ui-api/v1/contexts/{agent}/channels/messages/{way}", body
    )
    return sent.status_code


@pytest.mark.parametrize("ending", ["stopped", "killed"])
async def test_a_question_outlives_the_code_that_asked_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        for name, (question, _) in _QUESTIONS.items():
            script.when(
                f"Begin {name}.", f"answer = await (await me.dashboard.{question})"
            )
        script.when(
            "Ask for it again.",
            "try:\n"
            f"    await me.dashboard.{_QUESTIONS['permission'][0]}\n"
            "except Exception as held:\n"
            "    await me.dashboard.send(f'Held: {held}')",
        )
        agents: dict[str, str] = {}
        if ending == "stopped":
            async with open_lane_host(tmp_path) as host:
                await _ask_everything(Person(host), agents)
        else:
            agents = json.loads(
                await kill_host_at_cut(_host_that_is_killed, tmp_path, "asked")
            )
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            for name, agent in agents.items():
                [card] = await person.asked(agent)
                said = _QUESTIONS[name][1]
                assert await _answer(person, agent, card, said) == 200, name
                await _reads_the_answer(person, script, agent, card)
                assert await _answer(person, agent, card, said) == 409, name
                assert await person.cards(agent) == []
            # What was allowed after the restart is held from then on.
            await person.write(agents["permission"], "Ask for it again.")
            held = await person.told(agents["permission"], "Held:")
            assert "already available" in held


async def _reads_the_answer(
    person: Person, script: AgentScript, agent: str, card: Json
) -> None:
    """The answer wakes the Agent, which reads it beside what its code had asked."""

    title = str(member(member(card, "data"), "request")["title"])
    beside = (
        title,
        "The Host stopped while this CodeRun ran",
        f"from the person, replying to {card['message_id']}",
    )

    async def read() -> bool | None:
        for shown in script.received_payloads:
            known = request_text(shown)
            if "interaction_response" in input_text(shown) and all(
                part in known for part in beside
            ):
                assert known.count('"kind": "interaction_response"') == 1
                return True
        return None

    await person.until(read, f"the answer to {title!r}", context=agent)
