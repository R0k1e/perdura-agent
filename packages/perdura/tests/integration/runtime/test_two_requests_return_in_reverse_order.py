"""Two requests of one person go to two workspaces and come back in reverse order.

Personal opens a workspace for each request and delegates without awaiting.
The second task ends first. The Host restarts; the person then answers under
the first request, which reaches its workspace without a turn of Personal, and
that answer lets the first task end. Each result reaches its own request once.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_REPORT = """from pathlib import Path
path = Path(me.workspace) / "{name}"
path.write_text("done")
await item.complete(files=[path])"""


def _hand_over(instructions: str, task: tuple[str, str]) -> str:
    return (
        f"agent = await workspace.open({instructions!r})\n"
        f"item = await agent.delegate({task[0]!r} + {task[1]!r})\nitem.phase"
    )


def _quiet(state: ContextState) -> bool:
    return not state.code_runs.pending and all(
        fact.phase in SETTLED_RUN_PHASES for fact in inference_read_facts(state)
    )


def _inferences(state: ContextState) -> tuple[InferenceAdmission, ...]:
    """The Context's native inferences, in admission order."""

    return tuple(
        item for item in state.code_runs.admissions if item.lifecycle is not None
    )


def _receipts(state: ContextState, request: str) -> list[str]:
    return [
        attachment.name
        for message in state.communication.all_messages()
        if str(message.reply_to) == request
        for attachment in message.attachments
    ]


def _settlement_turns(state: ContextState) -> int:
    """The turns of Personal no message of the person started."""

    return sum(item.communication_origin is None for item in _inferences(state))


async def _personal_when(
    host: LaneHost, personal_id: str, returned: int
) -> ContextState:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal_id,
        predicate=lambda state: _quiet(state)
        and _settlement_turns(state) == returned
        and sum(row.outcome is not None for row in state.delegations) == returned,
        what=f"Personal to hold {returned} returned tasks and go idle",
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only repr-quoted literals and the id of the open WorkItem are inserted into fixed programs.",
)
@pytest.mark.anyio
async def test_each_result_reaches_its_own_request_once_across_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference(
        *([""] * 12),
        tasks={
            "total-the-invoice": "item.phase",
            "draw-the-chart": _REPORT.format(name="chart.txt"),
        },
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.answer_when(
            "first-request",
            execute_python_turn(
                "Hand over the invoice.",
                _hand_over("Invoices", ("total-", "the-invoice")),
            ),
        ).answer_when(
            "second-request",
            execute_python_turn(
                "Hand over the chart.", _hand_over("Charts", ("draw-", "the-chart"))
            ),
        )
        async with open_lane_host(tmp_path) as host:
            personal_id = await personal_context_id(host)
            first = await post_directed_message(host, personal_id, "first-request")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: _quiet(state) and len(state.delegations) == 1,
                what="Personal to hand over the first request",
            )
            second = await post_directed_message(host, personal_id, "second-request")
            personal = await _personal_when(host, personal_id, 1)
            assert _receipts(personal, first) == []
            assert _receipts(personal, second) == ["chart.txt"]
            turns = len(_inferences(personal))
            (open_task,) = (row for row in personal.delegations if row.outcome is None)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(open_task.receiver_context_id),
                predicate=lambda state: len(inference_read_facts(state)) > 1
                and _quiet(state),
                what="the invoice workspace to be reminded of its open task",
            )

        async with open_lane_host(tmp_path) as host:
            inference.answer_when(
                "number-is-42",
                execute_python_turn(
                    "Total the invoice with the number.",
                    f"item = me.get({str(open_task.work_item_id)!r})\n"
                    + _REPORT.format(name="invoice.txt"),
                ),
            )
            channel = operator_channel_id(ContextId(personal_id))
            answered = await host.http.post(
                f"/api/v1/contexts/{personal_id}/channels/{channel}/messages",
                json={"message": "number-is-42", "reply_to_message_id": first},
                headers=headers("answer-first", "answer-first"),
            )
            assert answered.status_code == 200, answered.text
            personal = await _personal_when(host, personal_id, 2)
            assert _receipts(personal, first) == ["invoice.txt"]
            assert _receipts(personal, second) == ["chart.txt"]
            # One turn takes the settled task; the person's answer took none.
            assert len(_inferences(personal)) == turns + 1
            assert _inferences(personal)[-1].communication_origin is None


__all__: list[str] = []
