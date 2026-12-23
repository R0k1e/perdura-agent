"""Code reaches an external chat only through the account and peer it may use."""

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.attached_im_chat import attach_chat, chat_activation_turns, set_rules
from helpers.conversation_runs import post_directed_message
from helpers.delivery_notice_inference import delivery_inputs
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.scripted_feishu_transport import (
    CreateMessageResponse,
    ScriptedFeishuTransport,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_FROM_CODE = "Written by code"
_REJECTION = "The chat refuses this message"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical Channel id is quoted into a fixed messaging program; no process or installer is generated.",
)
def _use_the_chat(channel_id: str, *, ask: bool) -> str:
    """Read, send and, when asked to, post a card; name what each one raised."""

    return (
        f"chat = me.get({channel_id!r})\n"
        "async def attempt(call):\n"
        "    try:\n"
        "        await call\n"
        "    except (OperationFailed, PermissionError):\n"
        "        return 'refused'\n"
        "    return 'done'\n"
        "read = await attempt(chat.messages(limit=1))\n"
        f"sent = await attempt(chat.send({_FROM_CODE!r}))\n"
        + (
            "asked = await attempt(chat.request_choice('Choose', 'Pick one.', "
            "question='Which?', options=[{'value': 'a', 'label': 'A'}, "
            "{'value': 'b', 'label': 'B'}]))\n"
            if ask
            else "asked = None\n"
        )
        + "(read, sent, asked)"
    )


def _questions(state: ContextState) -> tuple[PostedCommunicationMessage, ...]:
    """The questions the code posted; a refusal's own notice is not one."""

    return tuple(
        message
        for message in state.communication.all_messages()
        if isinstance(message.content, InteractionRequestContent)
        and (
            not isinstance(message.content.request, ApprovalRequest)
            or message.content.request.waits_for_decision
        )
    )


class _RejectingTransport(ScriptedFeishuTransport):
    def create_message(self, request):
        response = super().create_message(request)
        if _FROM_CODE in str(request.request_body.content):
            return CreateMessageResponse({"code": 230013, "msg": _REJECTION})
        return response


@pytest.mark.parametrize(
    ("account", "counterpart", "expected", "provider_refuses"),
    [
        ("none", "none", ("refused", "refused", "refused"), False),
        ("read_write", "none", ("refused", "refused", "refused"), False),
        ("read_write", "read", ("done", "refused", "refused"), False),
        ("read_write", "read_write", ("done", "done", None), False),
        ("read_write", "read_write", ("done", "done", None), True),
    ],
    ids=[
        "account-withdrawn",
        "peer-withdrawn",
        "peer-read-only",
        "allowed",
        "provider-refused",
    ],
)
async def test_code_uses_a_chat_only_with_its_account_and_peer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account: str,
    counterpart: str,
    expected: tuple[str | None, ...],
    provider_refuses: bool,
) -> None:
    store = tmp_path / "instance"
    transport = (
        _RejectingTransport(monkeypatch)
        if provider_refuses
        else ScriptedFeishuTransport(monkeypatch)
    )
    async with scripted_inference(
        store, monkeypatch, chat_activation_turns(transport.chat_id)
    ) as inference:
        async with open_lane_host(store) as host:
            try:
                chat = await attach_chat(host, inference, transport)
            finally:
                inference.release_first_response()
                transport.close()
        replies = ["Noted.", "The chat was tried."]
        if expected[1] == "done":
            replies.append("The delivery outcome is known.")
        inference.load(replies)
        inference.answer_when(
            "use-the-chat",
            execute_python_turn(
                "Use the chat.",
                _use_the_chat(chat.channel_id, ask=expected[2] is not None),
            ),
        )
        async with open_lane_host(store) as host:
            try:
                server = host_server_state(host.app)
                # The person returns to the workspace before changing its rules.
                await post_directed_message(host, chat.context_id, "Open again")
                await set_rules(
                    host,
                    chat.context_id,
                    {chat.account: account, chat.counterpart: counterpart},
                    key="change-the-chat",
                )
                delivered = len(transport.messages)
                await post_directed_message(host, chat.context_id, "use-the-chat")
                # Each call waits for the operator, who keeps the rule.
                for asked in range(expected[:2].count("refused")):
                    waiting = await wait_for_context_state(
                        server,
                        context_id=chat.context_id,
                        predicate=lambda state, asked=asked: (
                            len(_questions(state)) > asked
                        ),
                        what="the call to ask for what it lacks",
                    )
                    card = _questions(waiting)[asked]
                    assert isinstance(card.content, InteractionRequestContent)
                    assert isinstance(card.content.request, ApprovalRequest)
                    assert len(transport.messages) == delivered
                    kept = await host.http.post(
                        f"/api/v1/contexts/{chat.context_id}/channels/messages/respond",
                        json={
                            "channel_id": str(card.channel_id),
                            "reply_to_message_id": str(card.message_id),
                            "response": {"intent": "approval", "decision": "deny"},
                        },
                        headers=headers(
                            f"keep-the-rule-{asked}", f"keep-the-rule-{asked}"
                        ),
                    )
                    assert kept.status_code == 200, kept.text
                ended = await wait_for_context_state(
                    server,
                    context_id=chat.context_id,
                    # The code that attached the chat ran first.
                    predicate=lambda state: len(state.code_runs.settled) > 1,
                    what="the code to finish with the chat",
                )
                (_, run) = ended.code_runs.settled
                assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
                assert run.value_excerpt is not None
                assert literal_eval(run.value_excerpt) == expected
                if expected[1] == "done":
                    reported = await wait_for_context_state(
                        server,
                        context_id=chat.context_id,
                        predicate=lambda _: (
                            len(transport.messages) > delivered
                            and bool(delivery_inputs(inference.received_payloads))
                        ),
                        what="the provider to attempt the message and the Agent to read its outcome",
                    )
                    (posted,) = [
                        message
                        for message in reported.communication.all_messages()
                        if isinstance(message.content, TextMessageContent)
                        and message.content.text == _FROM_CODE
                    ]
                    (notice,) = delivery_inputs(inference.received_payloads)
                    if provider_refuses:
                        assert notice["kind"] == "communication.delivery_abandoned"
                        body = notice["body"]
                        assert isinstance(body, dict)
                        assert body["message_id"] == str(posted.message_id)
                        assert body["subject"] is None
                        assert _REJECTION in body["error_detail"]
                        assert body["outcome_note"] is None
                    else:
                        assert notice["kind"] == "communication.delivery_succeeded"
                        assert notice["body"] == {
                            "message_id": str(posted.message_id),
                            "subject": None,
                            "refused_recipients": [],
                        }
                texts = [str(content) for _, content in transport.messages[delivered:]]
                assert sum(_FROM_CODE in text for text in texts) == (
                    1 if expected[1] == "done" else 0
                )
            finally:
                transport.close()
