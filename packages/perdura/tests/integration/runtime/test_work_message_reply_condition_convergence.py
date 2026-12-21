"""Public runtime reproductions for Work, reply, and mailbox convergence.

A WorkItem's ``done_when`` is a check script that runs in a namespace-severed
context, never the agent's own live public namespace. That surface --
observation-grounded completion, namespace severance, zero-observation
refusal, and the filtered check tool surface -- is covered end-to-end by
``packages/perdura/tests/integration/runtime/test_a_completion_is_not_judged.py``.
"""

from __future__ import annotations

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import (
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_SEND_HANDLE_PROGRAM = execute_python_turn(
    "Sending one Message and retaining its reply Handle.",
    """greeting_work = await work.create(
    goal="Send one verified greeting.",
    refs=[me.mailbox[0][0]],
    done_when=["one verified greeting was sent"],
)
await greeting_work.start()
sent_message = await me.dashboard.send(text="Hello from the convergence test.")
await greeting_work.complete()
handle_type = type(sent_message).__name__
message_id = getattr(sent_message, "message_id", None)
greeting_phase = greeting_work.phase
report = {
    "handle_type": handle_type,
    "message_id": message_id,
    "greeting_phase": greeting_phase,
}""",
)

# KEEP: named_return_value of the Handle graph; unique assertion is this Step's send receipt.
_SEND_HANDLE_REPORT_PROGRAM = execute_python_turn(
    "Returning the reply Handle the previous Step retained.",
    """return report""",
)

# KEEP: unique assertion is the following Step reading this Step's recorded mailbox.
_FAIL_FIRST_STEP_PROGRAM = execute_python_turn(
    "Creating a controlled failed Step before history access.",
    """raise RuntimeError("advance to the historical mailbox verification Step")""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Build fixed historical mailbox reads and the validated JSON report writer; no caller code or process launch is supplied.",
)
def _read_history_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Reading the exact mailbox recorded for Step zero.",
        """historical_mailbox = me.mailbox[0]
recorded_message_ids = [
    str(item.meta["message_id"])
    for item in historical_mailbox
]
recorded_count = len(historical_mailbox)
report = {
    "count": recorded_count,
    "message_ids": recorded_message_ids,
}
"""
        + written_report_return(),
    )


async def _run(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    responses: tuple[str, ...],
    *,
    idempotency_key: str,
) -> RunOutcome:
    lane_inference.load(responses)
    result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="exercise Work and Message convergence",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        host.sdk, RemoteContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


@pytest.mark.asyncio(loop_scope="session")
async def test_send_returns_one_message_handle_after_legal_greeting_lifecycle(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    run = await _run(
        host,
        lane_inference,
        (OBSERVE_INPUT_PROGRAM, _SEND_HANDLE_PROGRAM, _SEND_HANDLE_REPORT_PROGRAM),
        idempotency_key="run:work-message-send-handle",
    )
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    assert isinstance(run.output, dict)
    assert run.output == {
        "handle_type": "CommunicationMessageHandle",
        "message_id": run.output["message_id"],
        "greeting_phase": "completed",
    }
    assert isinstance(run.output["message_id"], str)
    assert run.output["message_id"]

    # GTE-SEND-001: the Step after the send reads the receipt of what it sent and
    # no tool-result item for the send call itself -- the receipt carries the
    # content, so a bare reference to the sent message would say nothing more.
    steps = await host.read(read_test_context_steps, run.context_id)
    following_step = await host.read(
        read_test_context_step_context, run.context_id, steps[2].step_id
    )
    assert following_step.mailbox_items is not None
    item_names = tuple(
        str(item.message.meta.name) for item in following_step.mailbox_items
    )
    receipts_of_the_send = item_names.count("communication.message_posted")
    tool_results_of_the_send = sum(
        1
        for item in following_step.mailbox_items
        if str(item.message.meta.name).endswith(".tool_result")
        and str(item.message.data.get("tool", "")).endswith(".send")
    )
    assert (receipts_of_the_send, tool_results_of_the_send) == (1, 0), item_names


@pytest.mark.asyncio(loop_scope="session")
async def test_later_step_reads_exact_recorded_historical_mailbox(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    run = await _run(
        host,
        lane_inference,
        (_FAIL_FIRST_STEP_PROGRAM, _read_history_program()),
        idempotency_key="run:historical-mailbox",
    )
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    steps = await host.read(read_test_context_steps, run.context_id)
    step_zero = await host.read(
        read_test_context_step_context,
        run.context_id,
        steps[0].step_id,
    )
    assert step_zero.mailbox_items is not None
    # The same identity the Agent program above reads, `item.meta.message_id`,
    # from the recorded Dashboard view of that Step's mailbox. Step zero now
    # holds one item -- the Task's own `task.opening_brief` -- so this
    # comparison is exercised rather than being an empty list on both sides.
    expected_message_ids = [
        str(item.message.meta.message_id) for item in step_zero.mailbox_items
    ]
    assert await host.read(
        read_written_json_object,
        run.context_id,
        context="historical mailbox output",
    ) == {
        "count": len(step_zero.mailbox_items),
        "message_ids": expected_message_ids,
    }


pytestmark = pytest.mark.contract_family("runtime.messaging")


@pytest.mark.anyio
async def test_native_work_sends_one_message_and_retains_its_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (
        code_tool_turn(
            "Send one greeting from a WorkItem.",
            """request = next(row for row in (await me.dashboard.messages())["messages"]
               if row["data"].get("text") == "Send one verified greeting.")
greeting_work = await work.create(
    goal="Send one verified greeting.",
    refs=[request["message_id"]],
    done_when="One verified greeting was sent.",
)
await greeting_work.start()
sent_message = await me.dashboard.send(text="Hello from the convergence test.")
await greeting_work.complete()""",
        ),
        code_tool_turn(
            "Read the already committed message through the retained Handle.",
            """assert type(sent_message).__name__ == "CommunicationMessageHandle"
assert greeting_work.phase == "completed"
sent_message.message_id""",
        ),
        "The greeting was sent.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            context_id = await personal_context_id(host)
            request_id = await post_directed_message(
                host, context_id, "Send one verified greeting."
            )
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the greeting WorkItem and retained receipt to settle",
            )
            first, following = settled.code_runs.settled
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
            assert following.outcome is CodeRunOutcome.SUCCEEDED, following.traceback
            assert following.value_excerpt is not None
            message_id = literal_eval(following.value_excerpt)
            (sent,) = [
                message
                for message in settled.communication.messages
                if getattr(message.content, "text", None)
                == "Hello from the convergence test."
            ]
            assert str(sent.message_id) == message_id
            assert sent.code_run_id == str(first.claim.code_run_id)
            (work,) = settled.work.items
            assert work.phase.value == "completed"
            assert [str(ref.message_id) for ref in work.refs] == [request_id]
            assert not settled.steps
            assert inference.request_count == 3
            assert inference.exhausted_requests == 0
