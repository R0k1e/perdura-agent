"""A Task with a registered message wait can still send the person a file.

Recording the end of a Step that posted a Message while the Task still holds
a registered wait runs that wait's conditions over the Message. Those conditions read what the Task was shown of
it, so an attachment on the Message must be presentable there too: the Run
finishes and the person can open the file.
"""

from __future__ import annotations

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.grounded_work_prelude import grounded_programs
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from perdura.abi.plugin.channel import ChannelTextMessageData
from perdura.contracts.dashboard.channels import DashboardChannelMessagePage
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, ContextExecutionStatus
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.messaging"),
]

_PLAN_TEXT = "Week 1: ownership and borrowing.\n"
_SENT_TEXT = "The plan is attached."
_WAIT_THEN_SEND = execute_python_turn(
    "Wait for a reminder, then send the plan as a file.",
    "from pathlib import Path\n"
    "reminder = await events.subscribe(\n"
    "    source=events.source.timer.after(1.0),\n"
    "    action=events.action.msg(text='weekly reminder'),\n"
    ")\n"
    "await scenario_work.wait(reminder, timeout=3600)\n"
    f"Path('plan.md').write_text({_PLAN_TEXT!r})\n"
    f"await me.dashboard.send({_SENT_TEXT!r}, files=['plan.md'])\n"
    "await suspend()",
)
_FINISH_AFTER_THE_REMINDER = execute_python_turn(
    "The reminder fired; close the work.",
    "await scenario_work.cancel()\nreturn True",
)


async def test_a_task_waiting_on_a_message_sends_the_person_a_file(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(grounded_programs(_WAIT_THEN_SEND, _FINISH_AFTER_THE_REMINDER))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="Send the study plan.",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("waiting-task-sends-a-file"),
    )
    assert isinstance(created, Success), created
    completed = await wait_for_context_completion(
        host.sdk, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    run = completed.unwrap()
    assert run.execution_status is ContextExecutionStatus.IDLE, run.execution_error
    assert run.output is True

    context_id = ContextId(run.context_id)
    page = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/channels/"
        f"{operator_channel_id(context_id)}/messages"
    )
    assert page.status_code == 200, page.text
    sent = next(
        message
        for message in DashboardChannelMessagePage.model_validate(page.json()).messages
        if isinstance(message.data, ChannelTextMessageData)
        and message.data.text == _SENT_TEXT
    )
    (attachment,) = sent.attachments
    assert attachment.name == "plan.md"
    results = await host.http.get(f"/ui-api/v1/contexts/{context_id}/results")
    assert results.status_code == 200
    assert results.json()["items"] == []
    opened = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/resources/{attachment.resource_id}"
    )
    assert opened.status_code == 200, opened.text
    assert opened.text == _PLAN_TEXT
