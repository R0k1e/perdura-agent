"""A reply Handle held in an Agent variable can answer across CodeRuns."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.mailbox")

_INBOUND_TEXT = "Operator message whose reply Handle must outlive its CodeRun."
_FIRST_REPLY = "First reply, sent in the code that received the message."
_LATER_REPLY = "Second reply, sent one CodeRun later from the same held Handle."

_FIND_REQUEST = f"""page = await me.dashboard.messages(limit=10)
request = next(row for row in page["messages"]
               if row["data"].get("text") == {_INBOUND_TEXT!r})
request_id = request["message_id"]
"""

_HOLD_AND_REPLY = code_tool_turn(
    "Replying and retaining the reply Handle.",
    _FIND_REQUEST
    + f"""held_reply_handle = me.get(request_id)
forged_reply_refused = False
forged_reply = type(held_reply_handle)(channel_id=held_reply_handle.channel_id, owner_context_id=held_reply_handle.owner_context_id, reply_to_message_id="not-a-held-user-anchor")
try:
    await forged_reply.reply("forged response must never be posted")
except Exception:
    forged_reply_refused = True
first_receipt = await held_reply_handle.reply({_FIRST_REPLY!r})""",
)

_REUSE_THE_HELD_HANDLE = code_tool_turn(
    "Reusing the Handle held from the previous CodeRun.",
    f"""second_receipt = await held_reply_handle.reply({_LATER_REPLY!r})
report = {{
    "handle_type": type(held_reply_handle).__name__,
    "forged_reply_refused": forged_reply_refused,
    "channel_id": held_reply_handle.channel_id,
    "reply_to_message_id": held_reply_handle.reply_to_message_id,
    "first_message_id": first_receipt.message_id,
    "second_message_id": second_receipt.message_id,
}}
from pathlib import Path
import json
(Path(me.agentdir) / "report.json").write_text(json.dumps(report), encoding="utf-8")""",
)

_DIRECT_REPLY = code_tool_turn(
    "Replying on the Handle resolved from the inbound message.",
    _FIND_REQUEST + f"receipt = await me.get(request_id).reply({_FIRST_REPLY!r})",
)


@pytest.mark.anyio
async def test_a_held_reply_handle_still_replies_one_code_run_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (_HOLD_AND_REPLY, _REUSE_THE_HELD_HANDLE, "Both replies sent."),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            inbound = await post_directed_message(host, context, _INBOUND_TEXT)
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "Both replies sent." for note in state.code_runs.notes
                ),
                what="both CodeRuns using the anchored Handle to settle",
            )
            assert len(observed.code_runs.settled) == 2
            assert all(
                settled.outcome is CodeRunOutcome.SUCCEEDED
                for settled in observed.code_runs.settled
            )
            endpoint = context_endpoint_id(ContextId(context))
            replies = [
                message
                for message in observed.communication.all_messages()
                if message.sender_endpoint_id == endpoint
            ]
            assert [getattr(message.content, "text", None) for message in replies] == [
                _FIRST_REPLY,
                _LATER_REPLY,
            ]
            assert all(str(message.reply_to) == inbound for message in replies)
            report = json.loads(
                await host.read(
                    read_test_contextdir_file, ContextId(context), "report.json"
                )
            )
            assert report["handle_type"] == "ChannelHandle"
            assert report["forged_reply_refused"] is True
            assert report["reply_to_message_id"] == inbound
            assert report["channel_id"] == str(replies[0].channel_id)
            assert report["first_message_id"] == str(replies[0].message_id)
            assert report["second_message_id"] == str(replies[1].message_id)


@pytest.mark.anyio
async def test_the_handle_resolved_from_an_inbound_message_replies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (_DIRECT_REPLY, "Reply sent.")
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            inbound = await post_directed_message(host, context, _INBOUND_TEXT)
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "Reply sent." for note in state.code_runs.notes
                ),
                what="the CodeRun that answered the incoming message to settle",
            )
            (settled,) = observed.code_runs.settled
            assert settled.outcome is CodeRunOutcome.SUCCEEDED
            (reply,) = [
                message
                for message in observed.communication.all_messages()
                if str(message.reply_to) == inbound
            ]
            assert getattr(reply.content, "text", None) == _FIRST_REPLY
