"""Only a communication Message from a Context Channel can be answered.

The opening Message is a committed runtime fact, but it has no addressable
Channel Handle or reply anchor. An actual user Message carries both.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.persistence.context.layout import context_store_path
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.messaging")
_REPLY_TEXT = "Answering the message that arrived through the Channel."


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Insert only the actual opening Message id into a fixed native reply-refusal probe.",
)
def _probe_opening(opening_id: str) -> ExecutePythonTurn:
    return code_tool_turn(
        "Probe whether the opening fact permits a Channel reply.",
        f"""opening_id = {opening_id!r}
try:
    record = me.get(opening_id)
except OperationFailed as error:
    lookup_refused = type(error).__name__
else:
    raise AssertionError("A runtime opening fact resolved to a Handle")
try:
    await me.dashboard.send("Answering the opening fact.", reply_to=opening_id)
except OperationFailed as error:
    reply_refused = type(error).__name__
else:
    raise AssertionError("A runtime opening fact anchored a reply")
pending = await work.create(
    "Ask the Requester how to proceed.",
    refs=[],
    done_when=["the Requester answered"],
)
await pending.start()
await pending.cancel()
{{"lookup_refused": lookup_refused, "reply_refused": reply_refused}}""",
    )


class _OpeningProbeServer(QueuedInferenceServer):
    """Bind the held first model response to the committed opening fact."""

    def __init__(self) -> None:
        super().__init__(("Opening pending.", "The probe is complete."))
        self.opening_id: str | None = None
        self.hold_first_response()

    def _select_response(self) -> ScriptedTurn:
        turn = super()._select_response()
        if turn != "Opening pending.":
            return turn
        assert self.opening_id is not None
        return _probe_opening(self.opening_id)


@pytest.mark.anyio
async def test_a_runtime_record_carries_no_reply_capability_and_is_no_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with _OpeningProbeServer() as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "probe the opening fact",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("runtime-record-probe", "runtime-record-probe"),
            )
            assert created.status_code == 200, created.text
            context_id = ContextId(created.json()["context_id"])
            state = host_server_state(host.app)
            opening = await wait_for_context_state(
                state,
                context_id=str(context_id),
                predicate=lambda snapshot: snapshot.record.opened_message_id
                is not None,
                what="the committed Context opening Message",
            )
            opening_id = opening.record.opened_message_id
            assert opening_id is not None and opening.is_opening_input(opening_id)
            assert all(
                message.message_id != opening_id
                for message in opening.communication.messages
            )
            inference.opening_id = str(opening_id)
            inference.release_first_response()
            settled = await wait_for_context_state(
                state,
                context_id=str(context_id),
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and run_outcome(snapshot).status is not RunOutcomeStatus.PENDING,
                what="the reply refusal probe to settle",
            )
            (code,) = settled.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            result = run_outcome(settled)
            assert result.status is RunOutcomeStatus.RETURNED, result.error
            assert result.output == {
                "lookup_refused": "OperationFailed",
                "reply_refused": "OperationFailed",
            }
            assert not settled.communication.messages
            (item,) = settled.work.items
            assert item.phase.value == "cancelled"
            assert not settled.steps
    with sqlite3.connect(str(context_store_path(tmp_path, context_id))) as log:
        (name, source) = log.execute(
            "SELECT name, source FROM message_log WHERE message_id = ?",
            (str(opening_id),),
        ).fetchone()
    assert name == "context.opened"
    assert json.loads(source)["content_authority"] == "runtime"
    assert inference.request_count == 2


@pytest.mark.anyio
async def test_a_user_channel_message_answers_and_anchors_a_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    answer = code_tool_turn(
        "Answer the Requester and retain its canonical Work citation.",
        f"""page = await me.dashboard.messages()
inbound = next(row for row in page["messages"] if row["data"].get("text") == "Operator message to answer.")
inbound_id = inbound["message_id"]
receipt = await me.get(inbound_id).reply({_REPLY_TEXT!r})
pending = await work.create(
    "Wait for the Requester's next reply.",
    refs=[inbound_id],
    done_when=["the Requester replied again"],
)
await pending.start()
await pending.cancel()
{{"inbound_id": inbound_id, "receipt_message_id": receipt.message_id}}""",
    )
    async with scripted_inference(
        tmp_path, monkeypatch, ("Ready for the Requester.", answer, "Answered.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "answer one Channel message",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("channel-message-answer", "channel-message-answer"),
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
            channel_id = created.json()["channel_id"]
            state = host_server_state(host.app)
            await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the Context's opening inference to go idle",
            )
            inbound_id = await post_directed_message(
                host, context_id, "Operator message to answer."
            )
            answered = await wait_for_context_state(
                state,
                context_id=context_id,
                predicate=lambda snapshot: len(snapshot.runs) == 2
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the Requester's reply to commit and its inference to settle",
            )
            (code,) = answered.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            result = run_outcome(answered)
            assert result.status is RunOutcomeStatus.RETURNED, result.error
            assert isinstance(result.output, dict), result.output
            assert result.output["inbound_id"] == inbound_id
            receipt_id = result.output["receipt_message_id"]
            (item,) = answered.work.items
            assert [str(ref.message_id) for ref in item.refs] == [inbound_id]
            assert item.phase.value == "cancelled"
            channel = await host.http.get(
                f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages"
            )
            assert channel.status_code == 200, channel.text
            (receipt,) = [
                row
                for row in channel.json()["messages"]
                if row["message_id"] == receipt_id
            ]
            assert receipt["data"]["text"] == _REPLY_TEXT
            assert receipt["meta"]["reply_parent"]["message_id"] == inbound_id
            assert not answered.steps
            assert inference.request_count == 3
