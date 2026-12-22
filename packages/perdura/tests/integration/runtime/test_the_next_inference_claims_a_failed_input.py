"""The input of a failed inference passes to the next inference, which claims it.

Each inference claims every input pending when it begins. The provider
refuses the inference that answers one message, so that message stays
pending; the inference a later message starts claims it with its own input,
and both are read when that inference ends.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ProviderRefusal,
    QueuedInferenceServer,
    configure_local_provider,
)
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.primitive.identities import ContextId, MessageId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_REFUSED = ProviderRefusal(status=400, body={"error": {"message": "refused"}})


async def test_the_next_inference_claims_the_input_a_failed_one_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    with QueuedInferenceServer(("Ready.", _REFUSED, "Both are read.")) as inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            server = host_server_state(host.app)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Answer each message.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("failed-input-claim"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the opening inference to end",
            )
            failed_input = MessageId(
                await post_directed_message(host, context_id, "Please do the thing")
            )
            failed = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase is RunPhase.FAILED,
                what="the refused inference to fail",
            )
            failed_run = failed.runs[-1].invocation.run_id
            later_run = await converse(host, context_id, "Then do this instead")
            state = await server.services.runtime.context_snapshot(
                ContextId(context_id)
            )
    deliveries = {
        (str(item.run_id), item.phase)
        for item in state.inbox.deliveries
        if item.message_id == failed_input
    }
    assert deliveries == {
        (str(failed_run), RunInboxDeliveryPhase.CONSUMED),
        (later_run, RunInboxDeliveryPhase.CONSUMED),
    }
