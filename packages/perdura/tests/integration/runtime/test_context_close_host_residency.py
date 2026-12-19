"""A real Host closes Context residency before it records CLOSED."""

from __future__ import annotations

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from perdura.abi.context import ContextExecutionStatus, ContextLifecycle
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from perdura.sdk import ContextLifecycle as SdkContextLifecycle
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.context")

_PARK = execute_python_turn(
    "Wait for Context close while this Run is parked.",
    "await suspend()",
)


@pytest.mark.asyncio(loop_scope="session")
async def test_host_closes_residency_and_finalizes_a_context_with_a_waiting_run(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load((_PARK,))
    state = host_server_state(host.app)
    started_result = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="park until the owning Context closes",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:close-host-residency"),
    )
    assert isinstance(started_result, Success), started_result
    started = started_result.unwrap()
    owner = ContextId(started.context_id)
    before = await host.on_loop(
        wait_for_context_state,
        state,
        context_id=started.context_id,
        predicate=lambda snapshot: context_execution_status(snapshot)
        is ContextExecutionStatus.WAITING,
        what="the Context to wait before closing",
    )

    closed_result = await host.sdk.workspaces.archive(
        SdkContextId(str(owner)),
        PublicWorkspaceArchiveRequest(expected_revision=before.record.revision),
        wait_for_archived=True,
        idempotency_key=IdempotencyKey("context:close-host-residency"),
    )

    assert isinstance(closed_result, Success), closed_result
    closed = closed_result.unwrap()
    assert closed.lifecycle is SdkContextLifecycle.CLOSED
    after = state.services.runtime.resident_state(owner)
    assert after.record.lifecycle is ContextLifecycle.CLOSED
    assert after.runs == before.runs
