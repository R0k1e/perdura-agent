"""A mailbox reply Handle held in a variable still replies one Step later.

`me` is rebound every Step, so the mailbox items an Agent reads are rebuilt from
their private bindings each time. What the Agent keeps is an ordinary namespace
variable, and the question this answers is whether that variable is still a
working reply Handle after the Step whose mailbox produced it has ended. The
answer is only observable end to end: the reply is a real Message posted through
a real sandbox to a real channel, threaded under the inbound message the Handle
was derived from.
"""

from __future__ import annotations

import json

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_contextdir_file
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.primitive.identities import (
    ContextId as RuntimeContextId,
)
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk._generated.models import ChannelTextMessageData
from returns.result import Success

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()


_INBOUND_TEXT = "Operator message whose reply Handle must outlive its own Step."
_FIRST_REPLY = "First reply, sent in the Step that received the message."
_LATER_REPLY = "Second reply, sent one Step later from the same held Handle."

_WAIT_FOR_THE_OPERATOR = execute_python_turn(
    "Waiting for one operator Message.",
    """await suspend()""",
)

_HOLD_AND_REPLY = execute_python_turn(
    "Replying and retaining the reply Handle.",
    f"""request_mailbox_item = me.mailbox[me.step][0]
held_reply_handle = request_mailbox_item.handle
forged_reply_refused = False
forged_reply = type(held_reply_handle)(channel_id=held_reply_handle.channel_id, owner_context_id=held_reply_handle.owner_context_id, reply_to_message_id="not-a-held-user-anchor")
try:
    await forged_reply.reply("forged response must never be posted")
except Exception:
    forged_reply_refused = True
first_receipt = await held_reply_handle.reply({_FIRST_REPLY!r})""",
)

# A later Step. `held_reply_handle` is never re-derived from `me.mailbox`.
_REUSE_THE_HELD_HANDLE = execute_python_turn(
    "Reusing the Handle held from the previous Step.",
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
(Path(me.agentdir) / "report.json").write_text(json.dumps(report), encoding="utf-8")
return True""",
)

_ITEM_REPLY_PROGRAM = execute_python_turn(
    "Replying on the mailbox item itself.",
    f"""request_mailbox_item = me.mailbox[me.step][0]
receipt = await request_mailbox_item.reply({_FIRST_REPLY!r})
return True""",
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_held_mailbox_reply_handle_still_replies_one_step_later(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    _held_inference = lane_inference.load(
        (
            _WAIT_FOR_THE_OPERATOR,
            _HOLD_AND_REPLY,
            _REUSE_THE_HELD_HANDLE,
        )
    )
    state = host_server_state(host.app)
    started_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="hold one mailbox reply Handle across a Step boundary",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:held-mailbox-handle"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()

    await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: any(
            run.phase is RunPhase.WAITING for run in snapshot.runs
        ),
        what="the Context execution to suspend",
    )
    sent_result = await host.sdk.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message=_INBOUND_TEXT),
        idempotency_key=IdempotencyKey("held-mailbox-handle-inbound"),
    )
    assert isinstance(sent_result, Success), sent_result
    inbound_message_id = str(sent_result.unwrap().message_id)

    run_result = await wait_for_context_completion(
        host.sdk, ContextId(started.context_id)
    )
    assert isinstance(run_result, Success), run_result
    run = run_result.unwrap()
    messages_result = await host.sdk.channels.list_messages(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        limit=200,
    )
    assert isinstance(messages_result, Success), messages_result
    reply_texts = [
        message.data.text
        for message in messages_result.unwrap().messages
        if isinstance(message.data, ChannelTextMessageData)
        and message.meta.sender_endpoint_id
        == str(context_endpoint_id(RuntimeContextId(started.context_id)))
    ]

    assert reply_texts == [_LATER_REPLY, _FIRST_REPLY]

    assert run.status is RunOutcomeStatus.RETURNED, (
        f"location=test_held_mailbox_reply_handle cause=the run did not succeed, so the held Handle never sent context=outcome={run.status!r} error={run.error!r} output={run.output!r}"
    )

    report = json.loads(
        await host.read(
            read_test_contextdir_file,
            RuntimeContextId(run.context_id),
            "report.json",
        )
    )

    assert report["handle_type"] == "ChannelHandle", report

    assert report["forged_reply_refused"] is True, report

    assert report["reply_to_message_id"] == inbound_message_id, (
        f"location=test_held_mailbox_reply_handle cause=the held Handle lost the reply anchor of the message that produced it context=held_anchor={report['reply_to_message_id']!r} inbound_message_id={inbound_message_id!r}"
    )

    assert report["first_message_id"] != report["second_message_id"], (
        f"location=test_held_mailbox_reply_handle cause=the later Step reused the earlier receipt instead of sending context=output={report!r}"
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_a_communication_mailbox_item_reply_posts(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    """await me.mailbox[step][i].reply(...) posts through the anchored Handle."""

    _inference = lane_inference.load(
        (
            _WAIT_FOR_THE_OPERATOR,
            _ITEM_REPLY_PROGRAM,
        )
    )
    state = host_server_state(host.app)
    started_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="reply on the mailbox item itself",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:mailbox-item-reply"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()

    await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: any(
            run.phase is RunPhase.WAITING for run in snapshot.runs
        ),
        what="the Context execution to suspend",
    )
    sent_result = await host.sdk.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message=_INBOUND_TEXT),
        idempotency_key=IdempotencyKey("mailbox-item-reply-inbound"),
    )
    assert isinstance(sent_result, Success), sent_result

    run_result = await wait_for_context_completion(
        host.sdk, ContextId(started.context_id)
    )
    assert isinstance(run_result, Success), run_result
    run = run_result.unwrap()
    messages_result = await host.sdk.channels.list_messages(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        limit=200,
    )

    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert isinstance(messages_result, Success), messages_result
    posted_texts = [
        message.data.text
        for message in messages_result.unwrap().messages
        if isinstance(message.data, ChannelTextMessageData)
    ]
    assert _FIRST_REPLY in posted_texts


pytestmark = pytest.mark.contract_family("runtime.mailbox")
