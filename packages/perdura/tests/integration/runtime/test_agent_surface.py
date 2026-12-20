"""The Agent surface every CodeRun sees: calls, ids, replies, waits and events."""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.streaming_origin import StreamingOrigin
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program interpolates a repr-quoted URL of the local streaming fixture.",
)
async def test_a_call_submits_without_await_and_a_later_code_run_awaits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with StreamingOrigin() as origin:
        async with scripted_inference(
            tmp_path,
            monkeypatch,
            (
                code_tool_turn(
                    "Start the download and keep its Handle.",
                    f"transfer = web.download({origin.url('/hello')!r})",
                ),
                "The download is submitted.",
                code_tool_turn(
                    "Read the downloaded file.",
                    "from pathlib import Path\nPath(await transfer).read_text()",
                ),
                "The file says hello.",
            ),
        ):
            run_permissions_preview(tmp_path)
            async with open_lane_host(tmp_path) as host:
                context = await personal_context_id(host)
                server = host_server_state(host.app)
                await post_directed_message(host, context, "Start the download")
                started = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: len(state.code_runs.settled) == 1,
                    what="the CodeRun that only submits the download to settle",
                )
                (submitting,) = started.code_runs.settled
                assert submitting.outcome is CodeRunOutcome.SUCCEEDED, (
                    submitting.traceback
                )
                assert any(
                    operation.request.name == "web.download"
                    for operation in started.operations.operations
                )
                await post_directed_message(host, context, "Read the file")
                settled = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state: len(state.code_runs.settled) == 2,
                    what="the later CodeRun to await the stored download Handle",
                )
                reading = settled.code_runs.settled[-1]
                assert reading.outcome is CodeRunOutcome.SUCCEEDED, reading.traceback
                assert reading.value_excerpt == "'hello'"


def _own_message(state: ContextState, text: str) -> MessageId | None:
    own = context_endpoint_id(state.record.context_id)
    for message in state.communication.messages:
        content = message.content
        if (
            message.sender_endpoint_id == own
            and isinstance(content, TextMessageContent)
            and content.text == text
        ):
            return message.message_id
    return None


def _executing(state: ContextState, name: str) -> bool:
    return any(
        operation.request.name == name and operation.phase is OperationPhase.EXECUTING
        for operation in state.operations.operations
    )


@pytest.mark.anyio
async def test_me_get_returns_the_handle_an_id_names_and_refuses_a_code_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Name the item and the message by id.",
                "item = await work.create('Check invoice 42', "
                "done_when='The invoice total is recorded.')\n"
                "sent = await me.dashboard.send('Checking invoice 42')\n"
                "again = me.get(item.work_item_id)\n"
                "message = me.get(sent.message_id)\n"
                "try:\n"
                "    me.get('r_' + 'a' * 12)\n"
                "    refused = 'returned'\n"
                "except ValueError as error:\n"
                "    refused = 'CodeRun' in str(error)\n"
                "(type(again).__name__, again.work_item_id == item.work_item_id, "
                "type(message).__name__, message.message_id == sent.message_id, refused)",
            ),
            "Both ids resolved.",
            # The Runtime reminds the idle Agent of the item it left open.
            "It stays open.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Look up the ids")
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the CodeRun that resolves ids to settle",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == (
                "('WorkItemHandle', True, 'CommunicationMessageHandle', True, True)"
            )


@pytest.mark.anyio
async def test_a_sent_message_response_returns_the_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Ask for the filename and wait for the answer.",
                "m = await me.dashboard.send('Which file?')\n"
                "answer = await m.response()\n"
                "answer['text']",
                background=True,
            ),
            "I asked for the filename.",
            "The filename arrived.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Ask me for a file")
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _own_message(state, "Which file?") is not None
                and _executing(state, AWAIT_MESSAGE_REPLY),
                what="the CodeRun to await the reply to its question",
            )
            question = _own_message(waiting, "Which file?")
            channel = operator_channel_id(ContextId(context))
            posted = await host.http.post(
                f"/api/v1/contexts/{context}/channels/{channel}/messages",
                json={"message": "invoice.pdf", "reply_to_message_id": question},
                headers={"Idempotency-Key": "agent-surface-filename"},
            )
            assert posted.status_code == 200, posted.text
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the reply to resume the awaiting CodeRun",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == "'invoice.pdf'"


@pytest.mark.anyio
async def test_a_work_item_shows_the_question_it_waits_for_until_it_is_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Ask for approval and record the wait on the item.",
                "item = await work.create('Pay invoice 42', "
                "done_when='The payment is approved or declined.')\n"
                "question = await me.dashboard.send('Pay invoice 42?')\n"
                "await item.update(waiting_for=question)\n"
                "(await question.response())['text']",
                background=True,
            ),
            "I asked for approval.",
            "The approval arrived.",
            # The Runtime reminds the idle Agent of the item it left open.
            "It stays open.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Pay invoice 42")
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled)
                or (
                    any(item.waiting_for is not None for item in state.work.items)
                    and _executing(state, AWAIT_MESSAGE_REPLY)
                ),
                what="the WorkItem to record the question its code awaits",
            )
            assert not waiting.code_runs.settled, [
                (run.outcome, run.detail, run.traceback)
                for run in waiting.code_runs.settled
            ]
            (item,) = (
                item for item in waiting.work.items if item.waiting_for is not None
            )
            assert item.waiting_for is not None
            question = _own_message(waiting, "Pay invoice 42?")
            assert item.waiting_for.target_id == question
            channel = operator_channel_id(ContextId(context))
            posted = await host.http.post(
                f"/api/v1/contexts/{context}/channels/{channel}/messages",
                json={"message": "Approved.", "reply_to_message_id": question},
                headers={"Idempotency-Key": "agent-surface-approval"},
            )
            assert posted.status_code == 200, posted.text
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="the answer to resume the CodeRun",
            )
            (run,) = settled.code_runs.settled
            assert run.outcome is CodeRunOutcome.SUCCEEDED, run.traceback
            assert run.value_excerpt == "'Approved.'"
            assert settled.work.get(item.work_item_id).waiting_for is None
