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
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts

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
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase is RunPhase.SUCCEEDED,
                what="the greeting WorkItem and retained receipt to settle",
            )
            first, following = settled.code_runs.settled
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.traceback
            assert following.outcome is CodeRunOutcome.SUCCEEDED, following.traceback
            assert following.value_excerpt is not None
            message_id = literal_eval(following.value_excerpt)
            (sent,) = [
                message
                for message in settled.communication.all_messages()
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
