"""A message is answered by the next Host when an ordinary stop cut its turn."""

from __future__ import annotations

import math
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.provider_stream_liveness import wait_for_provider_stop
from perdura.infra.runtime import context_execution
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_ANSWER = execute_python_turn(
    "Answering.", 'await me.mailbox[me.step][0].reply("I am here.")\nreturn'
)


@pytest.mark.parametrize("stopping", [True, False])
async def test_a_turn_fails_only_for_what_happened_before_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopping: bool
) -> None:
    root = tmp_path / "instance"
    preparing = anyio.Event()

    async def refuse(*_args: object, **_options: object) -> None:
        preparing.set()
        if stopping:
            await wait_for_provider_stop(math.inf)
        raise PermissionError("Memory filesystem resource has ended")

    async with scripted_inference(root, monkeypatch, (_ANSWER,)):
        with monkeypatch.context() as patched:
            patched.setattr(context_execution, "prepare_step", refuse)
            async with open_lane_host(root) as host:
                context_id = await personal_context_id(host)
                await post_directed_message(host, context_id, "Are you there?")
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await preparing.wait()
                if not stopping:
                    await wait_for_context_state(
                        host_server_state(host.app),
                        context_id=context_id,
                        predicate=lambda state: state.runs[-1].phase
                        in SETTLED_RUN_PHASES,
                        what="the turn to fail",
                    )
        async with open_lane_host(root) as host:
            runtime = host_server_state(host.app).services.runtime
            await runtime.snapshot(ContextId(context_id))
            after = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase in SETTLED_RUN_PHASES,
                what="the turn to end",
            )
    assert [run.phase for run in after.runs] == [
        RunPhase.SUCCEEDED if stopping else RunPhase.FAILED
    ]
