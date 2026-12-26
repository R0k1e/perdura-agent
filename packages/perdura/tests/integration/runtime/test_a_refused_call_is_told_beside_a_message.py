"""The Agent learns how a call ended whose code had ended, whatever else came."""

import json
import threading
from pathlib import Path
from typing import Any

import anyio
import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns, set_rules
from helpers.context_view import ContextView
from helpers.conversation_runs import post_directed_message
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


async def test_a_call_refused_while_the_agent_is_busy_says_its_code_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = ScriptedFeishuTransport(monkeypatch)
    with _BusyModel(chat_activation_turns(transport.chat_id)) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            try:
                chat = await attach_chat(host, inference, transport)
                inference.load(["Noted."] * 6)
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

                def left(state: ContextView) -> bool:
                    return (
                        not state.open_code_runs
                        and all(
                            fact.phase in SETTLED_PHASES
                            for fact in state.inference_facts
                        )
                        and any(
                            call.request.name == ChannelOperation.SEND.value
                            and call.authorization is not None
                            and call.outcome is None
                            for call in state.operations
                        )
                    )

                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=agent,
                    predicate=left,
                    what="the code to end before its call",
                )
                [card] = await person.asked(agent)
                await post_directed_message(host, agent, _BUSY)
                assert await anyio.to_thread.run_sync(
                    inference.busy.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                await person.approve(agent, card, "deny")
                asked = await person.write(agent, _NEXT)
                inference.go_on.set()

                async def answered() -> dict[str, Any] | None:
                    return next(
                        (
                            read
                            for read in inference.inputs()
                            if read.get("message_id") == asked
                        ),
                        None,
                    )

                read = await person.until(answered, "the next input", context=agent)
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
            finally:
                inference.release_first_response()
                inference.go_on.set()
                transport.close()
