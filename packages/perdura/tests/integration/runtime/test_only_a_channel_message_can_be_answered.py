"""Only a communication Message from a Context Channel can be answered."""

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.work.records import WorkPhase
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.messaging")

_REPLY_TEXT = "Answering the message that arrived through the Channel."
_INBOUND = "Operator message to answer."


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Interpolate the repr-quoted opening record ID into fixed reply probes.",
)
def _probe_opening_record(record_id: str):
    return code_tool_turn(
        "Probing what the opening record lets an Agent do.",
        f"""record_id = {record_id!r}
try:
    me.get(record_id)
    resolved = True
except Exception:
    resolved = False
try:
    await me.dashboard.send("Answering the opening record.", reply_to=record_id)
    sent = True
except Exception:
    sent = False
pending = await work.create(
    "Ask the Requester how to proceed.",
    refs=[],
    done_when=["the Requester answered"],
)
await pending.start()
await pending.cancel()
(resolved, sent)""",
    )


@pytest.mark.anyio
async def test_a_runtime_record_carries_no_reply_capability_and_is_no_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(tmp_path, monkeypatch, ()) as inference:
        inference.hold_first_response()
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Probe the opening record.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("native-runtime-record-probe"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            opened = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: state.record.opened_message_id is not None,
                what="the committed Context opening record",
            )
            opening_id = str(opened.record.opened_message_id)
            inference.load((_probe_opening_record(opening_id), "The probes ended."))
            inference.release_first_response()
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "The probes ended." for note in state.code_runs.notes
                ),
                what="the native capability probes to settle",
            )
            (settled,) = observed.code_runs.settled
            assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
            assert literal_eval(settled.value_excerpt) == (False, False)
            endpoint = context_endpoint_id(observed.record.context_id)
            assert not any(
                message.sender_endpoint_id == endpoint
                for message in observed.communication.all_messages()
            )


_ANSWER_THE_REQUESTER = code_tool_turn(
    "Answering the Requester and citing their Message.",
    f"""page = await me.dashboard.messages(limit=10)
request = next(row for row in page["messages"]
               if row["data"].get("text") == {_INBOUND!r})
inbound = me.get(request["message_id"])
receipt = await inbound.reply({_REPLY_TEXT!r})
pending = await work.create(
    "Wait for the Requester's next reply.",
    refs=[inbound],
    done_when=["the Requester replied again"],
)
await pending.start()
await pending.cancel()
receipt.message_id""",
)


@pytest.mark.anyio
async def test_a_user_channel_message_answers_and_anchors_a_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (_ANSWER_THE_REQUESTER, "The message is answered.")
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            inbound = await post_directed_message(host, context, _INBOUND)
            observed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    note.text == "The message is answered."
                    for note in state.code_runs.notes
                ),
                what="the CodeRun replying and citing the inbound message",
            )
            (settled,) = observed.code_runs.settled
            assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
            (answer,) = [
                message
                for message in observed.communication.all_messages()
                if str(message.reply_to) == inbound
            ]
            assert getattr(answer.content, "text", None) == _REPLY_TEXT
            assert literal_eval(settled.value_excerpt) == str(answer.message_id)
            (item,) = observed.work.items
            assert item.phase is WorkPhase.CANCELLED
            assert [str(ref.message_id) for ref in item.refs] == [inbound]
