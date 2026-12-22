"""An alert sent on the Dashboard channel is listed for attention until it is read."""

from __future__ import annotations

import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from perdura.abi.plugin.channel import ChannelTextMessageData
from perdura.contracts.dashboard.channels import DashboardChannelMessagePage
from perdura.contracts.dashboard.contexts import (
    DashboardAttentionView,
    DashboardContextAlertView,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.messaging"),
]

_ALERT_TEXT = "Training loss diverged at step 4200."
_ORDINARY_TEXT = "Checkpoint 3 written."
_SEND_RUN = execute_python_turn(
    "Report one ordinary update and one alert with a file.",
    "from pathlib import Path\n"
    'Path("loss.csv").write_text("step,loss\\n4200,nan\\n")\n'
    f"await me.dashboard.send({_ORDINARY_TEXT!r})\n"
    f'await me.dashboard.send({_ALERT_TEXT!r}, files=["loss.csv"], alert=True)\n'
    + return_expression("True"),
)


async def _alerts(
    host: LaneHost, context_id: ContextId
) -> list[DashboardContextAlertView]:
    response = await host.http.get("/ui-api/v1/attention")
    assert response.status_code == 200, response.text
    view = DashboardAttentionView.model_validate(response.json())
    return [item for item in view.alerts if item.context_id == context_id]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The queued program writes a fixed workspace CSV, posts two fixed Dashboard messages and records a literal final value; it launches no process or dependency installation.",
)
async def test_an_alert_is_listed_until_the_reader_has_seen_it(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_SEND_RUN,))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Watch the training run.",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("alert-reaches-dashboard-run"),
    )
    assert isinstance(created, Success), created
    completed = await wait_for_store_completion(
        host.store_root, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(completed, Success), completed
    context_id = ContextId(completed.unwrap().context_id)
    channel_id = operator_channel_id(context_id)

    page = await host.http.get(
        f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/messages"
    )
    assert page.status_code == 200, page.text
    sent = {
        message.data.text: message
        for message in DashboardChannelMessagePage.model_validate(page.json()).messages
        if isinstance(message.data, ChannelTextMessageData)
    }
    alert, ordinary = sent[_ALERT_TEXT], sent[_ORDINARY_TEXT]
    assert [item.name for item in alert.attachments] == ["loss.csv"]

    listed = await _alerts(host, context_id)
    assert [(item.channel_id, item.message_id, item.excerpt) for item in listed] == [
        (channel_id, alert.message_id, _ALERT_TEXT)
    ]
    assert ordinary.message_id not in {item.message_id for item in listed}

    seen = await host.http.post(
        f"/ui-api/v1/contexts/{context_id}/channels/{channel_id}/seen",
        json={"through_message_id": str(alert.message_id)},
        headers={"Idempotency-Key": "alert-reaches-dashboard-seen"},
    )
    assert seen.status_code == 200, seen.text
    assert await _alerts(host, context_id) == []
