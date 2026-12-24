"""The input of a failed inference passes to the next inference, which claims it.

Each inference claims every input pending when it begins. The provider
refuses the inference that answers one message, so that message stays
pending; the inference a later message starts claims it with its own input,
and both are read by that inference.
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
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.inputs import conversation_input, inbox_id
from perdura.primitive.identities import ContextId, MessageId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_REFUSED = ProviderRefusal(status=400, body={"error": {"message": "refused"}})


def _latest_phase(state: ContextState) -> InferencePhase | None:
    admissions = state.code_runs.admissions
    if not admissions or admissions[-1].lifecycle is None:
        return None
    return admissions[-1].lifecycle.phase


async def test_the_next_inference_claims_the_input_a_failed_one_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
                predicate=lambda state: _latest_phase(state)
                is InferencePhase.SUCCEEDED,
                what="the opening inference to end",
            )
            failed_input = MessageId(
                await post_directed_message(host, context_id, "Please do the thing")
            )
            failed = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: _latest_phase(state) is InferencePhase.FAILED,
                what="the refused inference to fail",
            )
            failed_inference = failed.code_runs.admissions[-1].origin.operation_id
            await converse(host, context_id, "Then do this instead")
            state = await server.services.runtime.context_snapshot(
                ContextId(context_id)
            )
    input_id = inbox_id(state, failed_input)
    later = state.code_runs.admissions[-1]
    assert later.lifecycle is not None
    assert later.lifecycle.phase is InferencePhase.SUCCEEDED
    # The later inference took the input the failed one left, and read it.
    assert input_id in later.additional_input_ids
    assert [
        admission.origin.operation_id
        for admission in state.code_runs.admissions_reading(input_id)
    ] == [failed_inference, later.origin.operation_id]
    received = conversation_input(state, input_id)
    assert received is not None and received.claimed_by is not None
    assert received.claimed_by.consumer_id == str(later.origin.operation_id)
