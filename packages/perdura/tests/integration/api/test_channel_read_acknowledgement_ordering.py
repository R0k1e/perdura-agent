"""Channel read acknowledgements remain monotonic when requests complete out of order."""

from __future__ import annotations

import pytest
from helpers.host_context_observation import PARK_PROGRAM, wait_for_parked
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ChannelId, ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    PublicContextControlRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("public.api"),
]

_OPEN_RUN = execute_python_turn(
    "Open a Context for channel acknowledgement ordering.",
    PARK_PROGRAM,
)


async def test_stale_http_channel_read_acknowledgement_does_not_regress_cursor(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_OPEN_RUN,))
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Open the native Context operator channel.",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("channel-read-race-run"),
    )
    assert isinstance(created, Success), created
    context_id = ContextId(created.unwrap().context_id)
    await host.on_loop(
        wait_for_parked, host_server_state(host.app), context_id=str(context_id)
    )
    scheduling = await host.sdk.contexts.state(SdkContextId(str(context_id)))
    assert isinstance(scheduling, Success), scheduling
    paused = await host.sdk.contexts.pause(
        SdkContextId(str(context_id)),
        PublicContextControlRequest(
            expected_revision=scheduling.unwrap().control_revision
        ),
        idempotency_key=IdempotencyKey("channel-read-race-pause"),
    )
    assert isinstance(paused, Success), paused
    channel_id = ChannelId(str(operator_channel_id(context_id)))
    channel_path = f"/api/v1/contexts/{context_id}/channels/{channel_id}"

    first_response = await host.http.post(
        f"{channel_path}/messages",
        json={"message": "first message"},
        headers={
            "X-Request-ID": "channel-read-race-first",
            "Idempotency-Key": "channel-read-race-first-key",
        },
    )
    second_response = await host.http.post(
        f"{channel_path}/messages",
        json={"message": "second message"},
        headers={
            "X-Request-ID": "channel-read-race-second",
            "Idempotency-Key": "channel-read-race-second-key",
        },
    )
    assert first_response.status_code == 200, first_response.text
    assert second_response.status_code == 200, second_response.text
    first_message_id = first_response.json()["message_id"]
    second_message_id = second_response.json()["message_id"]

    latest = await host.http.post(
        f"{channel_path}/seen",
        json={"through_message_id": second_message_id},
        headers={
            "X-Request-ID": "channel-read-race-latest",
            "Idempotency-Key": "channel-read-race-latest-key",
        },
    )
    stale = await host.http.post(
        f"{channel_path}/seen",
        json={"through_message_id": first_message_id},
        headers={
            "X-Request-ID": "channel-read-race-stale",
            "Idempotency-Key": "channel-read-race-stale-key",
        },
    )

    assert latest.status_code == 200, latest.text
    assert stale.status_code == 200, stale.text
    assert stale.json() == {
        "channel_id": str(channel_id),
        "last_seen_info_message_id": second_message_id,
    }
