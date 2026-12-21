"""A native reply wait reads its canonical child Channel and consumes it once."""

import json
from ast import literal_eval
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.infra.runtime.context_execution import (
    ContextRunLoop,
    ExecutionConfigurations,
)
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.conversation_projection import claimed_answer
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateSpec

pytestmark = [
    pytest.mark.contract_family("runtime.messaging"),
    pytest.mark.no_dashboard_release_input,
]

_PARENT = "Wait for a child text reply"
_CHILD = "Reply to the parent message with pong."
_CHILD_INITIAL_NOTE = "I understand my instructions."

_PARENT_CODE = f"""
from pathlib import Path
Path('question.txt').write_text('request bytes')
child = await agents.create({_CHILD!r})
sent = await child.send('ping', files=['question.txt'])
waiting = await work.create('Read the child reply', done_when='pong received')
await waiting.start()
response = await sent.response()
assert response['text'] == 'pong'
reply = me.get(response['message_id'])
page = await reply.messages()
row = next(item for item in page['messages'] if item['message_id'] == response['message_id'])
assert row['meta']['reply_parent']['message_id'] == sent.message_id
assert Path(row['attachments'][0]['path']).read_text() == 'reply bytes'
Path('ack.txt').write_text('ack bytes')
await reply.reply('ack', files=['ack.txt'])
await waiting.complete()
response['text']
"""
_CHILD_CODE = """
from pathlib import Path
page = await me.parent.messages()
request = next(item for item in page['messages'] if item['data']['text'] == 'ping')
assert Path(request['attachments'][0]['path']).read_text() == 'request bytes'
Path('answer.txt').write_text('reply bytes')
answer = await me.parent.send('pong', reply_to=request['message_id'], files=['answer.txt'])
ack = await answer.response()
assert ack['text'] == 'ack'
page = await me.parent.messages()
row = next(item for item in page['messages'] if item['message_id'] == ack['message_id'])
assert row['meta']['reply_parent']['message_id'] == answer.message_id
assert Path(row['attachments'][0]['path']).read_text() == 'ack bytes'
7
"""


def _done(state: ContextState) -> bool:
    return any(
        code.outcome is not CodeRunOutcome.SUCCEEDED for code in state.code_runs.settled
    ) or (
        bool(state.runs)
        and (
            state.runs[-1].phase is RunPhase.FAILED
            or (
                bool(state.code_runs.settled)
                and state.runs[-1].phase is RunPhase.SUCCEEDED
            )
        )
    )


def _one_reply_claim(state: ContextState, text: str) -> PostedCommunicationMessage:
    (wait,) = tuple(
        operation
        for operation in state.operations.operations
        if operation.request.name == AWAIT_MESSAGE_REPLY
    )
    assert wait.outcome is OperationOutcome.SUCCEEDED
    message = claimed_answer(state, wait.operation_id)
    assert message is not None
    assert isinstance(message.content, TextMessageContent)
    assert message.content.text == text
    return message


@pytest.mark.anyio
async def test_a_parent_wait_reads_the_child_reply_from_the_child_channel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "message-round-trip"
    runtime = None
    held_child = False
    initialize = ContextRunLoop.__init__

    class AwaitingParentConfigurations:
        def __init__(self, delegate: ExecutionConfigurations) -> None:
            self.delegate = delegate

        def __getattr__(self, name: str):
            return getattr(self.delegate, name)

        async def prepare_configuration(self, configuration: ResolvedContext) -> None:
            nonlocal held_child
            await self.delegate.prepare_configuration(configuration)
            if runtime is None or held_child:
                return
            state = await runtime.context_snapshot(configuration.lineage[-1].context_id)
            if (
                state.record.instructions != _CHILD
                or state.record.parent_context_id is None
            ):
                return
            held_child = True
            parent_id = state.record.parent_context_id
            # The first reply belongs to the actual CodeRun already waiting for it.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not any(
                    operation.request.name == AWAIT_MESSAGE_REPLY
                    for operation in (
                        await runtime.context_snapshot(parent_id)
                    ).unsettled_operations()
                ):
                    await anyio.sleep(0.02)

    def initialize_loop(loop, *, configurations, **arguments):
        initialize(
            loop,
            configurations=AwaitingParentConfigurations(configurations),
            **arguments,
        )

    monkeypatch.setattr(ContextRunLoop, "__init__", initialize_loop)
    async with scripted_inference(
        root,
        monkeypatch,
        (
            code_tool_turn("Send and await a reply.", _PARENT_CODE, wait=120),
            _CHILD_INITIAL_NOTE,
            code_tool_turn("Answer and await acknowledgment.", _CHILD_CODE, wait=120),
            "Done.",
            "Done.",
        ),
    ) as inference:
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": _PARENT,
                    "spec": ContextCreateSpec(
                        model_id="fake-model", mcp_servers=()
                    ).model_dump(mode="json"),
                },
                headers=headers("round-trip-create", "round-trip-create"),
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])

            async def await_reply_round_trip(
                context_id: ContextId, *, run_count: int
            ) -> ContextState:
                state = await wait_for_context_state(
                    server,
                    context_id=str(context_id),
                    predicate=_done,
                    what="the Context to read its canonical reply",
                )
                for code in state.code_runs.settled:
                    assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
                assert not state.steps
                assert [run.phase for run in state.runs] == [
                    RunPhase.SUCCEEDED
                ] * run_count
                assert len(state.code_runs.settled) == 1
                return state

            parent: ContextState | None = None
            child: ContextState | None = None
            child_id: ContextId | None = None

            async def await_parent() -> None:
                nonlocal parent
                parent = await await_reply_round_trip(owner, run_count=1)

            async def await_child() -> None:
                nonlocal child, child_id
                activity = runtime.subscribe_activity()
                try:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        while True:
                            directory = runtime.state.contexts
                            children = directory.descendant_context_ids(owner)
                            if children:
                                (candidate,) = children
                                entry = directory.entry(candidate)
                                if (
                                    entry is not None
                                    and entry.phase is ContextProvisioningPhase.READY
                                ):
                                    child_id = candidate
                                    break
                            await activity.receive()
                finally:
                    await activity.aclose()
                assert child_id is not None
                child = await await_reply_round_trip(child_id, run_count=2)

            async with anyio.create_task_group() as group:
                group.start_soon(await_parent)
                group.start_soon(await_child)
            assert parent is not None and child is not None and child_id is not None
            parent_value = parent.code_runs.settled[0].value_excerpt
            child_value = child.code_runs.settled[0].value_excerpt
            assert parent_value is not None and literal_eval(parent_value) == "pong"
            assert child_value is not None and literal_eval(child_value) == 7
            (work,) = parent.work.items
            assert work.phase.value == "completed"
            response = _one_reply_claim(parent, "pong")
            ack = _one_reply_claim(child, "ack")
            messages = [
                item
                for item in child.communication.messages
                if isinstance(item.content, TextMessageContent)
            ]
            request = next(item for item in messages if item.content.text == "ping")
            assert {response.message_id, ack.message_id} <= {
                item.message_id for item in messages
            }
            assert response.channel_id == request.channel_id == ack.channel_id
            assert response.reply_to == request.message_id
            assert ack.reply_to == response.message_id
            opening, answered = child.runs
            opening_input = opening.invocation.input_message_id
            assert opening_input is not None and child.is_opening_input(opening_input)
            assert opening.invocation.communication_origin is None
            assert answered.invocation.input_message_id == request.message_id
            assert child.code_runs.records[0].run_id == answered.invocation.run_id
            (initial_note,) = tuple(
                note
                for note in child.code_runs.notes
                if note.inference_id == opening.invocation.operation_id
            )
            assert initial_note.text == _CHILD_INITIAL_NOTE
            ping = child.conversation_input(request.message_id)
            assert ping is not None
            assert ping.assigned_run_id == answered.invocation.run_id
            assert child.inbox.has_consumed(ping.message_id)
            assert inference.request_count == 5
            assert inference.exhausted_requests == 0
            execution_ids = {
                str(run.invocation.run_id)
                for state in (parent, child)
                for run in state.runs
            }
            assert not any(
                identity in json.dumps(payload)
                for payload in inference.received_payloads
                for identity in execution_ids
            )
            parent = await runtime.context_snapshot(owner)
            received = [
                item
                for item in parent.conversation_inputs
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
                    str(parent.inbox.frame(item.message_id).meta.name)
                    == "context.message_received"
                )
                assert not parent.inbox.has_frame(item.source_message_id)
                assert (
                    str(child.inbox.frame(item.source_message_id).meta.name)
                    == "communication.message_posted"
                )
        async with open_lane_host(root) as restarted:
            recovered = host_server_state(restarted.app).services.runtime
            recovered_parent = await recovered.context_snapshot(owner)
            recovered_child = await recovered.context_snapshot(child_id)
            assert recovered_parent.runs == parent.runs
            assert recovered_child.runs == child.runs, (
                tuple(run.invocation for run in child.runs),
                child.conversation_inputs,
                tuple(run.invocation for run in recovered_child.runs),
                recovered_child.conversation_inputs,
            )
            assert _one_reply_claim(recovered_parent, "pong") == response
            assert _one_reply_claim(recovered_child, "ack") == ack
            assert recovered_child.conversation_input(ping.message_id) == ping
            assert recovered_child.inbox.has_consumed(ping.message_id)
            assert [
                item
                for item in recovered_parent.conversation_inputs
                if item.source_context_id == child_id
            ] == received
            assert inference.request_count == 5
