"""A person answers a Feishu message before the Host has recorded its send."""

from __future__ import annotations

import threading
from pathlib import Path

import anyio
import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns
from helpers.context_view import ContextView
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ProviderRefusal,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


class _HeldTransport(ScriptedFeishuTransport):
    """Shows "One." in the chat and holds its receipt until `ended` is set."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, lost: bool) -> None:
        super().__init__(monkeypatch)
        self.shown = anyio.Event()
        self.ended = threading.Event()
        self.receipt = ""
        self._lost = lost

    def create_message(self, request: object) -> object:
        created = super().create_message(request)
        if "One." in str(self.messages[-1]):
            self.receipt = f"provider-{len(self.messages)}"
            self.loop.call_soon_threadsafe(self.shown.set)
            self.ended.wait()
            if self._lost:
                raise ConnectionResetError("The answer of the provider was lost")
        return created


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id is quoted into a fixed messaging program; no process or installer is generated.",
)
def _say_one(channel_id: str) -> str:
    return (
        "try:\n"
        f"    await me.get({channel_id!r}).send('One.')\n"
        "except OperationFailed:\n"
        "    pass"
    )


def _said(state: ContextView, text: str) -> PostedCommunicationMessage | None:
    return next(
        (
            message
            for message in state.messages
            if isinstance(message.content, TextMessageContent)
            and message.content.text == text
        ),
        None,
    )


@pytest.mark.parametrize("lost", [False, True], ids=["recorded", "never-learned"])
async def test_a_reply_arrives_once_the_send_it_answers_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    store = tmp_path / "instance"
    transport = _HeldTransport(monkeypatch, lost=lost)
    async with scripted_inference(
        store, monkeypatch, chat_activation_turns(transport.chat_id)
    ) as inference:
        async with open_lane_host(store) as host:
            try:
                chat = await attach_chat(host, inference, transport)
                inference.load(["Noted."] * 6)
                inference.answer_when(
                    "say-one", execute_python_turn("Say.", _say_one(chat.channel_id))
                )
                await post_directed_message(host, chat.context_id, "say-one")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await transport.shown.wait()
                    # Each returns once the Host has taken the message.
                    await transport.message(
                        "answer", "I mean this one", parent_id=transport.receipt
                    )
                    await transport.message("later", "And this comes after it")

                transport.ended.set()
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=chat.context_id,
                    predicate=lambda now: (
                        _said(now, "And this comes after it") is not None
                    ),
                    what="both messages of the person",
                )
                sent, answer, later = (
                    _said(state, text)
                    for text in ("One.", "I mean this one", "And this comes after it")
                )
                assert sent is not None and answer is not None and later is not None
                assert state.messages.index(answer) < state.messages.index(later)
                assert answer.reply_to == (None if lost else sent.message_id)
            finally:
                transport.ended.set()
                inference.release_first_response()
                transport.close()


async def test_a_group_request_that_fails_has_no_automatic_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = ScriptedFeishuTransport(monkeypatch)
    async with scripted_inference(
        tmp_path, monkeypatch, chat_activation_turns(transport.chat_id)
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            try:
                chat = await attach_chat(host, inference, transport)
                sent = len(transport.messages)
                refused = ProviderRefusal(
                    400, {"error": {"message": "prompt is too long"}}
                )
                inference.load((refused, refused, refused))
                await transport.message(
                    "group-question", "@_user_1 look at this", group=True
                )
                state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=chat.context_id,
                    predicate=lambda view: view.inference_needing_attention is not None
                    and not view.inference_needing_attention.maintenance,
                    what="the group request to fail",
                )
                [message] = [
                    m
                    for m in state.messages
                    if isinstance(m.content, TextMessageContent)
                    and "look at this" in m.content.text
                ]
                assert not any(m.reply_to == message.message_id for m in state.messages)
                assert len(transport.messages) == sent
                attention = (await host.http.get("/ui-api/v1/attention")).json()
                [failure] = attention["failed_inferences"]
                assert failure["model_failure"]["code"] == "context_overflow"
                completion = await host.http.get(
                    f"/api/v1/contexts/{chat.context_id}/completion"
                )
                assert completion.status_code == 200
                assert completion.json()["error"]["provider_code"] == "context_overflow"
                inference.load(("Recovered.",))
                await transport.message(
                    "next-group-question", "@_user_1 try again", group=True
                )
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=chat.context_id,
                    predicate=lambda view: any(
                        n.text == "Recovered." for n in view.notes
                    ),
                    what="the next question to be taken",
                )
            finally:
                transport.close()
