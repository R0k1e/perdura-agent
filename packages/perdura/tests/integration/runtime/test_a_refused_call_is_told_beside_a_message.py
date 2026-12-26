"""The Agent learns how a call ended whose code had ended, whatever else came."""

import json
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns, set_rules
from helpers.context_view import ContextView
from helpers.conversation_runs import post_directed_message
from helpers.damaged_rows import damaged_when_it_is_taken
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.person_at_the_host import Person
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    input_text,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.plugin.channel import ChannelOperation
from perdura.kernel.context.rows import INPUT

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_BUSY = "Keep busy"
_NEXT = "What now?"


class _BusyModel(QueuedInferenceServer):
    """A model that answers one message only when it is told to."""

    def __init__(self, turns: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(turns)
        self.busy, self.go_on = threading.Event(), threading.Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _BUSY in input_text(request.payload) and not self.go_on.is_set():
            self.busy.set()
            self.go_on.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return super()._answer_outside_the_script(request)

    def inputs(self) -> list[dict[str, Any]]:
        """The input of each request, as the model read it."""

        return [
            json.loads(message["content"].split("[Input]\n", 1)[1].splitlines()[0])
            for payload in self.received_payloads
            for message in payload["messages"]
            if isinstance(message["content"], str) and "[Input]\n" in message["content"]
        ]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id is quoted into a fixed messaging program; no process or installer is generated.",
)
def _send_and_go(channel_id: str) -> str:
    """Ask to send a message, and end without waiting for the person."""

    return (
        "import asyncio\n"
        f"chat = me.get({channel_id!r})\n"
        "try:\n"
        "    async with asyncio.timeout(1):\n"
        "        await chat.send('Written by code')\n"
        "except TimeoutError:\n"
        "    pass"
    )


@asynccontextmanager
async def _refused_while_busy(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[_BusyModel, Person, str]]:
    """A call is refused whose code has ended, while the Agent answers a message."""

    transport = ScriptedFeishuTransport(monkeypatch)
    inference = _BusyModel(chat_activation_turns(transport.chat_id))
    with inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            try:
                chat = await attach_chat(host, inference, transport)
                inference.load(["Noted."] * 8)
                agent, person = chat.context_id, Person(host)
                # Without a rule for the chat, a send asks the person.
                await set_rules(
                    host, agent, {chat.account: "read_write"}, key="ask-the-person"
                )
                inference.answer_when(
                    "Send it",
                    execute_python_turn("Send it.", _send_and_go(chat.channel_id)),
                )
                await post_directed_message(host, agent, "Send it")
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=agent,
                    predicate=_left_its_call,
                    what="the code to end before its call",
                )
                [card] = await person.asked(agent)
                await post_directed_message(host, agent, _BUSY)
                assert await anyio.to_thread.run_sync(
                    inference.busy.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                await person.approve(agent, card, "deny")
                yield inference, person, agent
            finally:
                inference.release_first_response()
                inference.go_on.set()
                transport.close()


def _left_its_call(state: ContextView) -> bool:
    return (
        not state.open_code_runs
        and all(fact.phase in SETTLED_PHASES for fact in state.inference_facts)
        and any(
            call.request.name == ChannelOperation.SEND.value
            and call.authorization is not None
            and call.outcome is None
            for call in state.operations
        )
    )


async def _read(
    inference: _BusyModel, person: Person, agent: str, message_id: str
) -> dict[str, Any]:
    """The input in which the model read this message."""

    async def found() -> dict[str, Any] | None:
        return next(
            (
                read
                for read in inference.inputs()
                if read.get("message_id") == message_id
            ),
            None,
        )

    return await person.until(found, "the message to be read", context=agent)


async def test_a_call_refused_while_the_agent_is_busy_says_its_code_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _refused_while_busy(tmp_path, monkeypatch) as (
        inference,
        person,
        agent,
    ):
        asked = await person.write(agent, _NEXT)
        inference.go_on.set()
        read = await _read(inference, person, agent, asked)
        settled = next(
            (item for item in read["claimed"] if "call_settled" in item), None
        )
        assert settled is not None, read
        call = settled["call_settled"]
        assert (call["name"], call["code_ended"], call["outcome"]) == (
            ChannelOperation.SEND.value,
            True,
            "failed",
        )
        assert call["code_run"]


async def test_an_input_damaged_once_it_was_taken_loses_no_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Agent answers the message, and reads which input beside it was lost."""

    async with _refused_while_busy(tmp_path, monkeypatch) as (
        inference,
        person,
        agent,
    ):

        def unread(state: ContextView) -> str | None:
            ends = state.ask(lambda rows: rows.where(INPUT, "unclaimed", "1"))
            return str(ends[0].message_id) if len(ends) == 1 else None

        state = await wait_for_context_state(
            host_server_state(person.host.app),
            context_id=agent,
            predicate=lambda state: unread(state) is not None,
            what="the end of the call to wait for the Agent",
        )
        lost = unread(state)
        assert lost is not None
        async with damaged_when_it_is_taken(tmp_path, agent, INPUT.name, lost):
            asked = await person.write(agent, _NEXT)
            inference.go_on.set()
            read = await _read(inference, person, agent, asked)
            (told,) = read["claimed"]
            assert told["input"]["message_id"] == lost
            assert lost in told["input"]["unreadable"]
            await person.rests(agent)
            later = await person.write(agent, "Still there?")
            assert "claimed" not in await _read(inference, person, agent, later)
            await person.rests(agent)
            page = await person.view(f"/ui-api/v1/contexts/{agent}/inferences")
            rows = page["items"]
            assert isinstance(rows, list)
            assert {row["phase"] for row in rows} == {"succeeded"}
