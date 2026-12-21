"""A native Context with a registered timer can send the person a file."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.channel import ChannelTextMessageData
from perdura.contracts.dashboard.channels import DashboardChannelMessagePage
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.messaging"),
]

_PLAN_TEXT = "Week 1: ownership and borrowing.\n"
_SENT_TEXT = "The plan is attached."
_WAIT_THEN_SEND = code_tool_turn(
    "Register a reminder and send the plan as a file.",
    "from pathlib import Path\n"
    "item = await work.create('Send the study plan', done_when='The plan is delivered.')\n"
    "await item.start()\n"
    "async def finish(event):\n"
    "    await item.cancel()\n"
    "    return True\n"
    "reminder = await events.subscribe(events.source.timer.after(1.0), finish, name='Finish after sending')\n"
    f"Path('plan.md').write_text({_PLAN_TEXT!r})\n"
    f"await me.dashboard.send({_SENT_TEXT!r}, files=['plan.md'])\n",
)


async def test_a_task_waiting_on_a_message_sends_the_person_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            _WAIT_THEN_SEND,
            "The file is attached.",
            "The registered timer will close the work.",
            "The reminder has finished.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Send the study plan.",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("waiting-task-sends-a-file"),
            )
            assert isinstance(created, Success), created
            completed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=created.unwrap().context_id,
                predicate=lambda state: any(
                    record.subscription_id is not None
                    and record.settled_message_id is not None
                    for record in state.code_runs.records
                ),
                what="the registered timer callback to settle",
            )
            (timer,) = [
                record for record in completed.events.subscriptions if record.fire_count
            ]
            assert timer.fire_count == 1
            (callback,) = [
                record
                for record in completed.code_runs.records
                if record.subscription_id == timer.subscription.subscription_id
            ]
            settled = completed.code_runs.settlement(callback.code_run_id)
            assert settled is not None
            assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.traceback
            assert settled.value_excerpt == "True"
            (item,) = completed.work.items
            assert item.phase is WorkPhase.CANCELLED

            context_id = ContextId(created.unwrap().context_id)
            page = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/channels/"
                f"{operator_channel_id(context_id)}/messages"
            )
            assert page.status_code == 200, page.text
            sent = next(
                message
                for message in DashboardChannelMessagePage.model_validate(
                    page.json()
                ).messages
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
