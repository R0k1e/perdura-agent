"""Ordinary Context replies cross the canonical Channel's owning store."""

import json
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.app.context_agent_messages import ContextAgentMessages
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.infra.runtime.context_execution import ContextRunLoop
from perdura.kernel.communication.message_commands import DirectDeliveryTarget
from perdura.kernel.communication.models import TextMessageContent
from perdura.primitive.identities import ContextId, EndpointId
from perdura.sdk import ContextCreateSpec

pytestmark = [
    pytest.mark.contract_family("runtime.messaging"),
    pytest.mark.no_dashboard_release_input,
]


@pytest.mark.anyio
@pytest.mark.parametrize("pause_before_reply", [False, True])
async def test_a_parent_wait_reads_the_child_reply_from_the_child_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pause_before_reply: bool
) -> None:
    root = tmp_path / "message-round-trip"
    dispatched_reply = anyio.Event()
    request_posted = anyio.Event()
    reply_starting, release_reply = anyio.Event(), anyio.Event()
    held_reply = False
    parent_context_id: ContextId | None = None
    execution_errors: list[str] = []
    initialize = ContextRunLoop.__init__
    runtime = None
    original_send = ContextAgentMessages.send

    def initialize_loop(loop, *, opening_facts, **arguments):
        async def start_after_request(*, run, filesystem):
            nonlocal held_reply, parent_context_id
            creator = (
                await runtime.context_snapshot(run.invocation.context_id)
            ).record.parent_context_id
            creator_parent = (
                None
                if creator is None
                else (await runtime.context_snapshot(creator)).record.parent_context_id
            )
            # Only the child's creator has a parent of its own: Personal has none.
            if creator_parent is not None:
                await request_posted.wait()
                # The child answers a parent that is already waiting. A reply
                # that lands while the parent's Step still runs wakes it by a
                # different path, and the paused-reply window never opens.
                parent_id = creator
                parent_context_id = ContextId(parent_id)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not any(
                        parent_run.phase is RunPhase.WAITING
                        for parent_run in (
                            await runtime.context_snapshot(parent_id)
                        ).runs
                    ):
                        await anyio.sleep(0.02)
            # The parent's next execution reads the reply. It is held by being
            # the parent's first one after the child ran.
            if (
                pause_before_reply
                and parent_context_id is not None
                and run.invocation.context_id == parent_context_id
                and not held_reply
            ):
                held_reply = True
                reply_starting.set()
                await release_reply.wait()
            return await opening_facts(run=run, filesystem=filesystem)

        initialize(loop, opening_facts=start_after_request, **arguments)

    async def observe_request_post(
        sender: ContextAgentMessages,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        message: str,
        files: tuple[str, ...],
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
        expected_sender: EndpointId,
    ) -> JsonObject:
        receipt = await original_send(
            sender,
            caller,
            context_id=context_id,
            message=message,
            files=files,
            delivery_targets=delivery_targets,
            expected_members=expected_members,
            expected_sender=expected_sender,
        )
        request_posted.set()
        return receipt

    monkeypatch.setattr(ContextRunLoop, "__init__", initialize_loop)
    monkeypatch.setattr(ContextAgentMessages, "send", observe_request_post)
    original_dispatch = (
        ContextConversationDispatcher.dispatch_pending_context_conversation
    )

    async def observe_reply_dispatch(
        dispatcher: ContextConversationDispatcher, context_id: ContextId
    ) -> None:
        await original_dispatch(dispatcher, context_id)
        if runtime is None:
            return
        state = await runtime.context_snapshot(context_id)
        execution_errors.extend(
            str(step.terminal.error)
            for step in state.steps
            if step.terminal is not None and step.terminal.error is not None
        )
        if any(
            isinstance(item.content, TextMessageContent) and item.content.text == "pong"
            for item in state.communication.messages
        ) or any(
            step.terminal is not None and step.terminal.error is not None
            for step in state.steps
        ):
            dispatched_reply.set()

    monkeypatch.setattr(
        ContextConversationDispatcher,
        "dispatch_pending_context_conversation",
        observe_reply_dispatch,
    )
    parent = execute_python_turn(
        "Create a child and wait for an ordinary reply to the sent Message.",
        "from pathlib import Path\n"
        'Path("question.txt").write_text("request bytes")\n'
        'child = await agents.create("Reply to the parent message with pong.")\n'
        'sent = await child.send(text="ping", files=["question.txt"])\n'
        "sent_id = sent.message_id\n"
        'waiting = await work.create(goal="Read the child reply", refs=[me.context], done_when=["pong received"])\n'
        "await waiting.start()\n"
        "await suspend()",
    )
    reply = execute_python_turn(
        "Reply on the received Message's canonical Channel.",
        'request = next(item for item in me.mailbox[me.step] if item.meta["name"] == "communication.message_posted" and item.gist["content"]["text"] == "ping")\n'
        "from pathlib import Path\n"
        'assert Path(request.gist["attachments"][0]["path"]).read_text() == "request bytes"\n'
        'Path("answer.txt").write_text("reply bytes")\n'
        'answer = await request.reply("pong", files=["answer.txt"])\nanswer_id = answer.message_id\nreturn 7',
    )
    finish = execute_python_turn(
        "Read the ordinary reply after its registered wait resolves.",
        'response = next(item for item in me.mailbox[me.step] if item.meta["name"] == "communication.message_posted" and item.gist["content"]["text"] == "pong")\n'
        'reply_text = response.gist["content"]["text"]\n'
        'assert Path(response.gist["attachments"][0]["path"]).read_text() == "reply bytes"\n'
        'assert response.meta["reply_to"] == sent_id\n'
        'Path("ack.txt").write_text("ack bytes")\n'
        'await response.reply("ack", files=["ack.txt"])\n'
        "await waiting.complete()\nreturn reply_text",
    )
    acknowledge = execute_python_turn(
        "Read the parent's reply on the original Channel.",
        'ack = next(item for item in me.mailbox[me.step] if item.meta["name"] == "communication.message_posted" and item.gist["content"]["text"] == "ack")\n'
        'assert ack.meta["reply_to"] == answer_id\n'
        'assert Path(ack.gist["attachments"][0]["path"]).read_text() == "ack bytes"\n'
        "return 7",
    )
    async with scripted_inference(
        root, monkeypatch, (parent, reply, finish, acknowledge)
    ) as inference:
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "Wait for a child text reply",
                    "spec": ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ).model_dump(mode="json"),
                },
                headers=headers("round-trip-create", "round-trip-create"),
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await dispatched_reply.wait()
            assert execution_errors == []
            retained = await host_server_state(
                host.app
            ).services.runtime.context_snapshot(owner)
            assert any(
                isinstance(item.content, TextMessageContent)
                and item.content.text == "pong"
                for item in retained.communication.messages
            ), retained
            if pause_before_reply:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await reply_starting.wait()
                current = await host.http.get(f"/api/v1/contexts/{owner}/state")
                paused = await host.http.post(
                    f"/api/v1/contexts/{owner}:pause",
                    json={"expected_revision": current.json()["control_revision"]},
                    headers=headers("reply-pause", "reply-pause"),
                )
                release_reply.set()
                assert paused.status_code == 200, paused.text
                paused_state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=str(owner),
                    predicate=lambda state: state.runs[-1].phase is RunPhase.PAUSED,
                    what="the queued reply execution to settle before resuming",
                )
                assert not paused_state.runs[-1].step_ids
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
                host_server_state(host.app),
                context_id=str(owner),
                predicate=lambda state: (
                    len(state.steps) >= 2 and state.runs[-1].phase is RunPhase.SUCCEEDED
                )
                or any(
                    step.terminal is not None and step.terminal.error is not None
                    for step in state.steps
                ),
                what="the parent execution reading its child's ordinary reply",
            )
            errors = [
                str(step.terminal.error)
                for step in settled.steps
                if step.terminal is not None and step.terminal.error is not None
            ]
            assert errors == [], "\n".join(errors)
            assert settled.runs[0].phase is RunPhase.WAITING
            if pause_before_reply:
                assert settled.runs[1].phase is RunPhase.PAUSED
                assert (
                    settled.runs[-1].configuration.settings.user_timezone
                    == "Asia/Tokyo"
                )
            (work,) = settled.work.items
            assert work.phase.value == "completed"
            children = host_server_state(
                host.app
            ).services.runtime.state.contexts.descendant_context_ids(owner)
            (child_id,) = children
            child = await host_server_state(host.app).services.runtime.context_snapshot(
                child_id
            )
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(child_id),
                predicate=lambda state: (
                    len(state.runs) == 2 and state.runs[-1].phase is RunPhase.SUCCEEDED
                )
                or any(
                    step.terminal is not None and step.terminal.error is not None
                    for step in state.steps
                ),
                what="the child reading the parent's anchored file reply",
            )
            child_errors = [
                str(step.terminal.error)
                for step in child.steps
                if step.terminal is not None and step.terminal.error is not None
            ]
            assert child_errors == [], "\n".join(child_errors)
            assert inference.request_count == 4
            execution_ids = {
                str(run.invocation.run_id)
                for state in (settled, child)
                for run in state.runs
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
                for item in child.communication.messages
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
                assert (
                    str(child.inbox.frame(item.source_message_id).meta.name)
                    == "communication.message_posted"
                )
            parent_runs, child_runs = len(settled.runs), len(child.runs)
        async with open_lane_host(root) as restarted:
            recovered_parent = await host_server_state(
                restarted.app
            ).services.runtime.context_snapshot(owner)
            recovered_child = await host_server_state(
                restarted.app
            ).services.runtime.context_snapshot(child_id)
            assert len(recovered_parent.runs) == parent_runs
            assert len(recovered_child.runs) == child_runs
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
            assert inference.request_count == 4
