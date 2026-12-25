"""An approval that code asks for in an outside chat reaches the person's Dashboard.

The chat's Channel holds the Agent and the outside person only. The Dashboard of
the Context joins it with the card, so the person can read the card and answer.
"""

from ast import literal_eval
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns, set_rules
from helpers.context_view import ContextView
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import NetworkNamespace, PermissionLevel
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id and one fixed requirement are quoted into a messaging program; no process or installer is generated.",
)
def _ask_in_the_chat(channel_id: str) -> str:
    requirement = network_endpoint_requirement(
        http_destination("http://sheet.example.test/"),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.TASK,
        level=PermissionLevel.READ_WRITE,
    ).model_dump(mode="json")
    return (
        f"asked = [{{'requirements': [{requirement!r}], 'reason': 'Fetch the sheet'}}]\n"
        "try:\n"
        f"    outcome = (await me.get({channel_id!r}).request_approval(asked))['decision']\n"
        "except Exception as failure:\n"
        "    outcome = str(failure)\n"
        "(outcome,)"
    )


def _cards(state: ContextView) -> tuple[PostedCommunicationMessage, ...]:
    return tuple(
        message
        for message in state.messages
        if isinstance(message.content, InteractionRequestContent)
        and isinstance(message.content.request, ApprovalRequest)
    )


async def test_a_person_answers_in_the_dashboard_what_code_asked_in_a_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    transport = ScriptedFeishuTransport(monkeypatch)
    async with scripted_inference(
        store, monkeypatch, chat_activation_turns(transport.chat_id)
    ) as inference:
        async with open_lane_host(store) as host:
            try:
                chat = await attach_chat(host, inference, transport)
            finally:
                inference.release_first_response()
                transport.close()
        inference.load(["Noted.", "The person answered."])
        inference.answer_when(
            "ask-in-the-chat",
            execute_python_turn("Ask in the chat.", _ask_in_the_chat(chat.channel_id)),
        )
        async with open_lane_host(store) as host:
            try:
                server = host_server_state(host.app)
                await post_directed_message(host, chat.context_id, "Open again")
                await set_rules(
                    host,
                    chat.context_id,
                    {chat.account: "read_write", chat.counterpart: "read_write"},
                    key="use-the-chat",
                )
                closed = await host.http.patch(
                    "/ui-api/v1/settings/instance",
                    json={"execution": {"network": False}},
                    headers=headers("close-the-network", "close-the-network"),
                )
                assert closed.status_code == 200, closed.text
                await post_directed_message(host, chat.context_id, "ask-in-the-chat")
                asked = await wait_for_context_state(
                    server,
                    context_id=chat.context_id,
                    # The code that attached the chat ran first.
                    predicate=lambda state: (
                        bool(_cards(state)) or len(state.code_run_ends) > 1
                    ),
                    what="the code to ask in the chat",
                )
                assert _cards(asked), asked.code_run_ends[-1].value_excerpt
                (card,) = _cards(asked)
                assert str(card.channel_id) == chat.channel_id
                answered = await host.http.post(
                    f"/ui-api/v1/contexts/{chat.context_id}/channels/messages/respond",
                    json={
                        "channel_id": str(card.channel_id),
                        "reply_to_message_id": str(card.message_id),
                        "response": {"intent": "approval", "decision": "approve"},
                    },
                    headers=headers("answer", "answer"),
                )
                assert answered.status_code == 200, answered.text
                ended = await wait_for_context_state(
                    server,
                    context_id=chat.context_id,
                    predicate=lambda state: len(state.code_run_ends) > 1,
                    what="the code to read the answer",
                )
                (_, run) = ended.code_run_ends
                assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
                assert run.value_excerpt is not None
                assert literal_eval(run.value_excerpt) == ("approve",)
            finally:
                transport.close()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id and one fixed requirement are quoted into a messaging program; no process or installer is generated.",
)
def _ask_for_the_person(needed: dict[str, object]) -> str:
    """Ask on the Dashboard for the person of the chat, and wait for the answer."""

    asked = [{"requirements": [needed], "reason": "Write to this person"}]
    return f"await me.dashboard.request_approval({asked!r})\n"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id is quoted into a fixed messaging program; no process or installer is generated.",
)
def _send_twice(channel_id: str) -> str:
    return (
        "outcomes = []\n"
        "for text in ('Written first', 'Written second'):\n"
        "    try:\n"
        f"        await me.get({channel_id!r}).send(text)\n"
        "        outcomes.append('sent')\n"
        "    except (OperationFailed, PermissionError):\n"
        "        outcomes.append('refused')\n"
        "tuple(outcomes)"
    )


@pytest.mark.parametrize("restarts", [False, True], ids=["same-code", "after-restart"])
async def test_an_asked_approval_admits_one_later_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restarts: bool
) -> None:
    """The first send uses the approval up, whichever Host runs it; the next asks."""

    store = tmp_path / "instance"
    transport = ScriptedFeishuTransport(monkeypatch)
    async with scripted_inference(
        store, monkeypatch, chat_activation_turns(transport.chat_id)
    ) as inference:
        async with open_lane_host(store) as host:
            try:
                chat = await attach_chat(host, inference, transport)
            finally:
                inference.release_first_response()
                transport.close()
        needed = {
            "object": chat.counterpart.model_dump(mode="json"),
            "level": "read_write",
        }
        ask = _ask_for_the_person(needed)
        send = _send_twice(chat.channel_id)
        inference.load(["Noted.", "Read.", "Done.", "Done."])
        inference.answer_when(
            "ask-for-the-person",
            execute_python_turn("Ask.", ask if restarts else ask + send),
        )
        inference.answer_when("send-twice", execute_python_turn("Send.", send))

        def ended(count: int):
            # The code that attached the chat ran first.
            return lambda state: len(state.code_run_ends) > count

        async def answer(host, card, decision: str) -> None:
            answered = await host.http.post(
                f"/ui-api/v1/contexts/{chat.context_id}/channels/messages/respond",
                json={
                    "channel_id": str(card.channel_id),
                    "reply_to_message_id": str(card.message_id),
                    "response": {"intent": "approval", "decision": decision},
                },
                headers=headers(f"{decision}-it", f"{decision}-it"),
            )
            assert answered.status_code == 200, answered.text

        async def seen(host, predicate, what: str) -> ContextView:
            return await wait_for_context_state(
                host_server_state(host.app),
                context_id=chat.context_id,
                predicate=predicate,
                what=what,
            )

        async with AsyncExitStack() as hosts:
            host = await hosts.enter_async_context(open_lane_host(store))
            hosts.callback(transport.close)
            await post_directed_message(host, chat.context_id, "Open again")
            await set_rules(
                host, chat.context_id, {chat.account: "read_write"}, key="use-the-chat"
            )
            delivered = len(transport.messages)
            await post_directed_message(host, chat.context_id, "ask-for-the-person")
            asked = await seen(host, lambda state: bool(_cards(state)), "the question")
            (question,) = _cards(asked)
            await answer(host, question, "approve")
            if restarts:
                await seen(host, ended(1), "the code that asked to end")
                await hosts.aclose()
                host = await hosts.enter_async_context(open_lane_host(store))
                hosts.callback(transport.close)
                await post_directed_message(host, chat.context_id, "send-twice")
            last = 2 if restarts else 1
            again = await seen(
                host,
                lambda state: len(_cards(state)) > 1 or ended(last)(state),
                "the second send to ask for itself",
            )
            assert len(_cards(again)) == 2, [
                (run.value_excerpt, run.traceback) for run in again.code_run_ends
            ]
            await answer(host, _cards(again)[1], "deny")
            settled = await seen(host, ended(last), "the code to end")
            run = settled.code_run_ends[-1]
            assert run.value_excerpt is not None, run.traceback
            assert literal_eval(run.value_excerpt) == ("sent", "refused")
            await seen(
                host,
                lambda _: any(
                    "Written first" in str(item)
                    for item in transport.messages[delivered:]
                ),
                "the chat to receive the first send",
            )
            assert not any(
                "Written second" in str(item) for item in transport.messages[delivered:]
            )
