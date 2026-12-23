"""Ordinary Context replies cross the canonical Channel's owning store."""

import json
import threading
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import post_directed_message
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    ProviderRequest,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateSpec

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.messaging"),
    pytest.mark.no_dashboard_release_input,
]


_PARENT_GOAL = "Wait for a child text reply"
_CHILD_GOAL = "Reply to the parent message with pong."
_PARENT_ROUTE = f"instructions]\\n{_PARENT_GOAL}"
_CHILD_ROUTE = f"instructions]\\n{_CHILD_GOAL}"


def _ended(state: ContextState, count: int | None = None) -> bool:
    """Whether `count` inferences (any, if None) ran and the latest succeeded."""
    facts = inference_read_facts(state)
    return (
        bool(facts)
        and (count is None or len(facts) == count)
        and facts[-1].phase is RunPhase.SUCCEEDED
        and state.code_runs.active_inference() is None
    )


_CHILD_REPLY = code_tool_turn(
    "Reply on the received Message's canonical Channel.",
    """from pathlib import Path
page = await me.parent.messages()
request = next(row for row in page["messages"] if row["data"].get("text") == "ping")
assert Path(request["attachments"][0]["path"]).read_text() == "request bytes"
Path("answer.txt").write_text("reply bytes")
answer = await me.get(request["message_id"]).reply("pong", files=["answer.txt"])
answer_id = answer.message_id
7""",
)


class _HeldChildReply(GoalRoutedInferenceServer):
    """Wait at the Provider before the child sends its ordinary reply."""

    def __init__(self) -> None:
        super().__init__()
        self.reply_requested = threading.Event()
        self.release_reply = threading.Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        answer = super()._answer_outside_the_script(request)
        if answer is _CHILD_REPLY:
            self.reply_requested.set()
            assert self.release_reply.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return answer


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Insert only the actual Context opening Message id into a fixed request program.",
)
def _send_ping(opening_id: str) -> ExecutePythonTurn:
    return code_tool_turn(
        "Send a Message and keep the WorkItem open until the reply.",
        f"""from pathlib import Path
Path("question.txt").write_text("request bytes")
waiting = await work.create(goal="Read the child reply", refs=[{opening_id!r}], done_when=["pong received"])
await waiting.start()
sent = await child.send(text="ping", files=["question.txt"])
await waiting.update(waiting_for=sent)
sent_id = sent.message_id""",
    )


@pytest.mark.anyio
@pytest.mark.parametrize("pause_before_reply", [False, True])
async def test_a_parent_wait_reads_the_child_reply_from_the_child_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pause_before_reply: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "message-round-trip"
    finish = code_tool_turn(
        "Read the ordinary reply and finish the WorkItem.",
        """from pathlib import Path
entry = next(entry for entry in me.context.tail if entry["kind"] == "message" and entry["text"].endswith("\\npong"))
(message_id,) = entry["sources"]
message = me.get(message_id)
page = await message.messages()
response = next(row for row in page["messages"] if row["message_id"] == message_id)
assert Path(response["attachments"][0]["path"]).read_text() == "reply bytes"
assert response["meta"]["reply_parent"]["message_id"] == sent_id
Path("ack.txt").write_text("ack bytes")
await message.reply("ack", files=["ack.txt"])
await waiting.complete()
response["data"]["text"]""",
    )
    acknowledge = code_tool_turn(
        "Read the parent's reply on the original Channel.",
        """from pathlib import Path
page = await me.parent.messages()
ack = next(row for row in page["messages"] if row["data"].get("text") == "ack")
assert ack["meta"]["reply_parent"]["message_id"] == answer_id
assert Path(ack["attachments"][0]["path"]).read_text() == "ack bytes"
7""",
    )
    with _HeldChildReply() as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.enqueue_for(
            _PARENT_ROUTE,
            code_tool_turn(
                "Create a child.",
                'child = await agents.create("Reply to the parent message with pong.")',
            ),
        )
        inference.enqueue_for(_PARENT_ROUTE, "The child is created.")
        inference.enqueue_for(_CHILD_ROUTE, "Ready for the parent.")
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": _PARENT_GOAL,
                    "spec": ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ).model_dump(mode="json"),
                },
                headers=headers("round-trip-create", "round-trip-create"),
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            opened = await wait_for_context_state(
                server,
                context_id=str(owner),
                predicate=_ended,
                what="the parent's child creation to settle",
            )
            (child_id,) = runtime.state.contexts.descendant_context_ids(owner)
            created_child = await wait_for_context_state(
                server,
                context_id=str(child_id),
                predicate=_ended,
                what="the child opening observation to settle without assigned work",
            )
            assert not created_child.work.items
            assert not created_child.code_runs.records
            assert opened.record.opened_message_id is not None
            inference.enqueue_for(
                _PARENT_ROUTE, _send_ping(str(opened.record.opened_message_id))
            )
            inference.enqueue_for(_PARENT_ROUTE, "The request is sent.")
            inference.enqueue_for(_CHILD_ROUTE, _CHILD_REPLY)
            inference.enqueue_for(_CHILD_ROUTE, "Replied to the parent.")
            inference.enqueue_for(_PARENT_ROUTE, finish)
            inference.enqueue_for(_PARENT_ROUTE, "The reply was verified.")
            inference.enqueue_for(_CHILD_ROUTE, acknowledge)
            inference.enqueue_for(_CHILD_ROUTE, "Acknowledgement verified.")
            try:
                await post_directed_message(host, str(owner), "Send the request now")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await anyio.to_thread.run_sync(
                        inference.reply_requested.wait, abandon_on_cancel=True
                    )
                waiting = await wait_for_context_state(
                    server,
                    context_id=str(owner),
                    predicate=lambda state: _ended(state, 2),
                    what="the parent idle with the WorkItem still open",
                )
                assert waiting.work.items[0].phase.value == "active"
                if pause_before_reply:
                    current = await host.http.get(f"/api/v1/contexts/{owner}/state")
                    paused = await host.http.post(
                        f"/api/v1/contexts/{owner}:pause",
                        json={"expected_revision": current.json()["control_revision"]},
                        headers=headers("reply-pause", "reply-pause"),
                    )
                    assert paused.status_code == 200, paused.text
                inference.release_reply.set()
                retained = await wait_for_context_state(
                    server,
                    context_id=str(owner),
                    predicate=lambda state: sum(
                        item.source_context_id == child_id
                        for item in state.conversation_inputs
                    )
                    >= 2,
                    what="the ordinary reply retained on the parent's owning Context",
                )
                if pause_before_reply:
                    assert retained.record.paused
                    assert len(inference_read_facts(retained)) == len(
                        inference_read_facts(waiting)
                    )
                    assert retained.code_runs.records == waiting.code_runs.records
                    configuration = await host.http.get(
                        f"/ui-api/v1/contexts/{owner}/settings"
                    )
                    changed = await host.http.patch(
                        f"/ui-api/v1/contexts/{owner}/settings",
                        json={
                            "expected_revision": configuration.json()["revision"],
                            "patch": {"profile": {"user_timezone": "Asia/Tokyo"}},
                        },
                        headers=headers("reply-configuration", "reply-configuration"),
                    )
                    assert changed.status_code == 200, changed.text
                    current = await host.http.get(f"/api/v1/contexts/{owner}/state")
                    resumed = await host.http.post(
                        f"/api/v1/contexts/{owner}:resume",
                        json={"expected_revision": current.json()["control_revision"]},
                        headers=headers("reply-resume", "reply-resume"),
                    )
                    assert resumed.status_code == 200, resumed.text
                settled = await wait_for_context_state(
                    server,
                    context_id=str(owner),
                    predicate=lambda state: _ended(state, 3),
                    what="the parent inference reading its child's ordinary reply",
                )
            finally:
                inference.release_reply.set()
            assert all(
                code.outcome is CodeRunOutcome.SUCCEEDED
                for code in settled.code_runs.settled
            ), settled.code_runs.settled
            if pause_before_reply:
                latest = settled.code_runs.admissions[-1]
                assert (
                    settled.inference_configuration(
                        latest.configuration_ref.sha256
                    ).settings.user_timezone
                    == "Asia/Tokyo"
                )
            (work,) = settled.work.items
            assert work.phase.value == "completed"
            assert [str(ref.message_id) for ref in work.refs] == [
                str(opened.record.opened_message_id)
            ]
            assert len(settled.code_runs.settled) == 3
            assert not settled.steps
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(child_id),
                predicate=lambda state: _ended(state, 3),
                what="the child reading the parent's anchored file reply",
            )
            assert all(
                code.outcome is CodeRunOutcome.SUCCEEDED
                for code in child.code_runs.settled
            ), child.code_runs.settled
            assert len(child.code_runs.settled) == 2
            assert not child.steps
            assert inference.request_count == 11
            execution_ids = {
                str(fact.inference_id)
                for state in (settled, child)
                for fact in inference_read_facts(state)
            }
            leaks = []
            for request_index, payload in enumerate(inference.received_payloads):
                assert isinstance(payload, dict)
                provider_messages = payload.get("messages")
                assert isinstance(provider_messages, list)
                for message_index, message in enumerate(provider_messages):
                    assert isinstance(message, dict)
                    content = json.dumps(message)
                    for execution_id in execution_ids:
                        if execution_id in content:
                            at = content.index(execution_id)
                            leaks.append(
                                (
                                    request_index,
                                    message_index,
                                    message.get("role"),
                                    execution_id,
                                    content[
                                        max(0, at - 80) : at + len(execution_id) + 80
                                    ],
                                )
                            )
            assert leaks == []
            messages = [
                item
                for item in child.communication.all_messages()
                if isinstance(item.content, TextMessageContent)
            ]
            request = next(item for item in messages if item.content.text == "ping")
            response = next(item for item in messages if item.content.text == "pong")
            assert response.channel_id == request.channel_id
            assert response.reply_to == request.message_id
            ack = next(item for item in messages if item.content.text == "ack")
            assert ack.channel_id == response.channel_id
            assert ack.reply_to == response.message_id
            settled = await host_server_state(
                host.app
            ).services.runtime.context_snapshot(owner)
            received = [
                item
                for item in settled.conversation_inputs
                if item.source_context_id == child_id
            ]
            assert {item.source_message_id for item in received} == {
                request.message_id,
                response.message_id,
                ack.message_id,
            }
            assert len(received) == 3
            assert all(item.message_id != item.source_message_id for item in received)
            for item in received:
                assert (
                    str(settled.inbox.frame(item.message_id).meta.name)
                    == "context.message_received"
                )
                assert not settled.inbox.has_frame(item.source_message_id)
                # The child's own post joins its tail without an Inbox frame.
                if item.source_message_id == response.message_id:
                    assert not child.inbox.has_frame(item.source_message_id)
                    continue
                assert (
                    str(child.inbox.frame(item.source_message_id).meta.name)
                    == "communication.message_posted"
                )
            parent_runs = len(inference_read_facts(settled))
            child_runs = len(inference_read_facts(child))
        async with open_lane_host(root) as restarted:
            recovered_parent = await host_server_state(
                restarted.app
            ).services.runtime.context_snapshot(owner)
            recovered_child = await host_server_state(
                restarted.app
            ).services.runtime.context_snapshot(child_id)
            assert len(inference_read_facts(recovered_parent)) == parent_runs
            assert len(inference_read_facts(recovered_child)) == child_runs
            assert (
                len(
                    [
                        item
                        for item in recovered_parent.conversation_inputs
                        if item.source_context_id == child_id
                    ]
                )
                == 3
            )
            assert inference.request_count == 11
