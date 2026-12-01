"""Only a communication Message from a Context Channel can be answered.

A Run with no Requester Message holds only runtime records; the opening brief
is one of them. The Agent reads it, tries the reply capability a Channel
Message carries, and tries it as a wait(target) ReplyAnchor. A Run in which a
user posts a Message shows the contrast: that item answers and anchors a wait.
"""

from __future__ import annotations

import pytest
from helpers.context_completion import (
    wait_for_context_completion,
    wait_for_context_result,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from perdura.sdk._generated.models import ChannelTextMessageData
from returns.result import Success

_REPLY_TEXT = "Answering the message that arrived through the Channel."

_PROBE_THE_OPENING_BRIEF = execute_python_turn(
    "Probing what the opening brief lets an Agent do.",
    """brief = next(
    item
    for item in me.mailbox[me.step]
    if item.meta["name"] == "run.opening_brief"
)
members = (
    "reply",
    "messages",
    "thread",
    "request_approval",
    "request_confirmation",
    "request_input",
    "request_secret",
    "request_choice",
    "request_choices",
)
held = [name for name in members if hasattr(brief, name)]
member_errors = {}
for name in members:
    try:
        getattr(brief, name)
    except AttributeError as error:
        member_errors[name] = str(error)
try:
    await brief.reply("Answering the opening brief.")
    reply_error = None
except Exception as error:
    reply_error = str(error)
pending = await work.create(
    "Ask the Requester how to proceed.",
    refs=[],
    done_when=["the Requester answered"],
)
await pending.start()
try:
    await pending.wait(brief)
    wait_error = None
except Exception as error:
    wait_error = str(error)
await pending.cancel()
report = {
    "brief_name": brief.meta["name"],
    "brief_authority": brief.meta["authority"],
    "held": held,
    "member_errors": member_errors,
    "reply_error": reply_error,
    "wait_error": wait_error,
}""",
)

_WAIT_FOR_THE_REQUESTER = execute_python_turn(
    "Waiting for one Requester Message.",
    """await suspend()""",
)

_ANSWER_THE_REQUESTER = execute_python_turn(
    "Answering the Requester and anchoring a wait on the Message.",
    f"""inbound = me.mailbox[me.step][0]
receipt = await inbound.reply({_REPLY_TEXT!r})
pending = await work.create(
    "Wait for the Requester's next reply.",
    refs=[inbound],
    done_when=["the Requester replied again"],
)
await pending.start()
await pending.wait(inbound, timeout=600)
await pending.withdraw()
await pending.cancel()
report = {{
    "inbound_name": inbound.meta["name"],
    "receipt_message_id": receipt.message_id,
}}""",
)

_RETURN_REPORT = execute_python_turn(
    "Returning the report the previous Step observed.",
    """return report""",
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_runtime_record_carries_no_reply_capability_and_is_no_anchor(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_PROBE_THE_OPENING_BRIEF, _RETURN_REPORT))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="probe the opening brief",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:runtime-record-probe"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_context_completion(
        host.sdk, ContextId(created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is ContextGoalStatus.RETURNED, run.error
    report = run.output
    assert isinstance(report, dict), report

    brief_name = str(report["brief_name"])
    brief_authority = str(report["brief_authority"])
    assert brief_authority == "runtime", report
    assert report["held"] == [], (
        "location=test_only_a_channel_message_can_be_answered "
        "cause=a runtime record exposes reply capability "
        f"context=held={report['held']!r}"
    )
    member_errors = report["member_errors"]
    assert isinstance(member_errors, dict), report
    refusals = [
        str(report["reply_error"]),
        str(report["wait_error"]),
        *(str(message) for message in member_errors.values()),
    ]
    assert len(member_errors) == 9, member_errors
    for refusal in refusals:
        assert brief_name in refusal, refusal
        assert "record" in refusal, refusal


@pytest.mark.asyncio(loop_scope="session")
async def test_a_user_channel_message_answers_and_anchors_a_wait(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    _inference = lane_inference.load(
        (_WAIT_FOR_THE_REQUESTER, _ANSWER_THE_REQUESTER, _RETURN_REPORT)
    )
    state = host_server_state(host.app)
    started_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="answer one Channel message",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:channel-message-answer"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    execution_state = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.WAITING
            or snapshot.runs[-1].phase
            in {RunPhase.FAILED, RunPhase.CANCELLED, RunPhase.SUCCEEDED}
            or snapshot.record.goal_outcome is not None
        ),
        what="Context execution to reach WAITING",
    )
    assert execution_state.runs[-1].phase is RunPhase.WAITING, execution_state.runs[-1]
    sent_result = await host.sdk.channels.send_message(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        MessageRequest(message="Operator message to answer."),
        idempotency_key=IdempotencyKey("channel-message-answer-inbound"),
    )
    assert isinstance(sent_result, Success), sent_result

    execution_state = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: bool(snapshot.runs)
        and (
            snapshot.runs[-1].phase is RunPhase.SUCCEEDED
            or snapshot.runs[-1].phase in {RunPhase.FAILED, RunPhase.CANCELLED}
            or snapshot.record.goal_outcome is not None
        ),
        what="Context execution to reach SUCCEEDED",
    )
    assert execution_state.runs[-1].phase is RunPhase.SUCCEEDED, execution_state.runs[
        -1
    ]
    run_result = await wait_for_context_result(host.sdk, ContextId(started.context_id))
    assert isinstance(run_result, Success), run_result
    run = run_result.unwrap()
    messages_result = await host.sdk.channels.list_messages(
        ContextId(started.context_id),
        ChannelId(started.channel_id),
        limit=200,
    )

    assert run.status is ContextGoalStatus.RETURNED, run.error
    assert isinstance(run.output, dict), run.output
    assert run.output["inbound_name"] == "communication.message_posted"
    assert run.output["receipt_message_id"]
    assert isinstance(messages_result, Success), messages_result
    posted_texts = [
        message.data.text
        for message in messages_result.unwrap().messages
        if isinstance(message.data, ChannelTextMessageData)
    ]
    assert _REPLY_TEXT in posted_texts


pytestmark = pytest.mark.contract_family("runtime.messaging")
