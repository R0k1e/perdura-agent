"""A real Host closes Context residency before it records CLOSED."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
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

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_WAIT_FOR_CLOSE = code_tool_turn(
    "Wait for Context close.",
    "import asyncio\n"
    "await me.dashboard.send('Code waiting for close.')\n"
    "await asyncio.Event().wait()",
    background=True,
    notify="never",
)


async def test_host_closes_residency_and_finalizes_a_context_with_waiting_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (_WAIT_FOR_CLOSE, "Waiting for close.")
    ):
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            started_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Wait until the owning Context closes.",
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
            before = await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: bool(snapshot.code_runs.running)
                and bool(inference_read_facts(snapshot))
                and inference_read_facts(snapshot)[-1].phase is RunPhase.SUCCEEDED
                and any(
                    getattr(message.content, "text", None) == "Code waiting for close."
                    for message in snapshot.communication.all_messages()
                ),
                what="the native CodeRun to wait before closing",
            )
            (claim,) = before.code_runs.running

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
            assert not after.code_runs.running
            (settlement,) = after.code_runs.settled
            assert settlement.claim == claim
            assert settlement.outcome is CodeRunOutcome.CANCELLED
