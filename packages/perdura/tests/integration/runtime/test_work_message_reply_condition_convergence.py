"""Public runtime reproductions for Work, reply, and mailbox convergence.

A WorkItem's ``done_when`` is a check script that runs in a namespace-severed
context, never the agent's own live public namespace. That surface --
observation-grounded completion, namespace severance, zero-observation
refusal, and the filtered check tool surface -- is covered end-to-end by
``packages/perdura/tests/integration/runtime/test_a_completion_is_not_judged.py``.
"""

from __future__ import annotations

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.http_app import (
    read_test_context_steps,
    read_test_run_step_context,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.sdk import (
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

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

_READ_HISTORY_PROGRAM = execute_python_turn(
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
) -> ContextCompletionReport:
    lane_inference.load(responses)
    result = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="exercise Work and Message convergence",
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
    assert run.status is ContextGoalStatus.RETURNED, run.error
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
        read_test_run_step_context, run.context_id, steps[2].run_id, steps[2].step_id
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
        (_FAIL_FIRST_STEP_PROGRAM, _READ_HISTORY_PROGRAM),
        idempotency_key="run:historical-mailbox",
    )
    assert run.status is ContextGoalStatus.RETURNED, run.error
    steps = await host.read(read_test_context_steps, run.context_id)
    step_zero = await host.read(
        read_test_run_step_context,
        run.context_id,
        steps[0].run_id,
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
