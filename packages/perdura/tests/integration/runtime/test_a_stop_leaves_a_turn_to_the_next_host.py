"""A message is answered by the next Host when an ordinary stop cut its turn."""

from __future__ import annotations

import math
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.provider_stream_liveness import wait_for_provider_stop
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.runtime import context_execution
from perdura.infra.runtime.execution.live_step_execution import LiveAgentStepExecution
from perdura.infra.runtime.execution.sandbox_step_adapter import SandboxStepAdapter
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.execution.sandbox_errors import SandboxCrashError
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.run.final_failure import awaits_system_recovery
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
]

_ANSWER = execute_python_turn(
    "Answering.",
    'question = [item for item in me.mailbox[me.step] if item.meta["authority"] == "user"][-1]\n'
    'await question.reply("I am here.")\nreturn',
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


@pytest.mark.parametrize(
    ("owner", "boundary"),
    [
        (LiveAgentStepExecution, "run"),
        (LiveAgentStepExecution, "restore_namespace"),
        (SandboxStepAdapter, "start"),
        (SandboxStepAdapter, "execute"),
    ],
)
async def test_a_stop_during_sandbox_work_leaves_the_step_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: type, boundary: str
) -> None:
    root = tmp_path / "instance"
    reached = anyio.Event()
    original = getattr(owner, boundary)

    async def stop_here(*args, **kwargs):
        if boundary == "execute":
            await original(*args, **kwargs)
        reached.set()
        await wait_for_provider_stop(math.inf)
        if boundary == "execute":
            raise SandboxCrashError("Lost the sandbox after the reply")
        return await original(*args, **kwargs)

    answer = execute_python_turn(
        "Answering.",
        "from pathlib import Path\n"
        'with (Path(me.agentdir) / "sent").open("a") as sent:\n'
        '    sent.write("1")\n' + _ANSWER.code,
    )
    async with scripted_inference(root, monkeypatch, (_ANSWER,)) as provider:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            if boundary == "restore_namespace":
                await converse(host, context_id, "First question")
            if boundary == "execute":
                provider.load((answer,))
            with monkeypatch.context() as patched:
                patched.setattr(owner, boundary, stop_here)
                message = await post_directed_message(
                    host, context_id, "Are you there?"
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await reached.wait()
                state = await host_server_state(host.app).services.runtime.snapshot(
                    ContextId(context_id)
                )
                run_id = state.runs[-1].invocation.run_id
                step = state.active_step(run_id)
                assert step is not None
        next_turn = (
            execute_python_turn("Done.", "return") if boundary == "execute" else _ANSWER
        )
        provider.load((next_turn, next_turn))
        async with open_lane_host(root) as host:
            server = host_server_state(host.app)
            await server.services.runtime.snapshot(ContextId(context_id))
            after = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: state.runs[-1].phase in SETTLED_RUN_PHASES
                and not awaits_system_recovery(state.runs[-1]),
                what="the interrupted turn and any replacement to settle",
            )
            channel = operator_channel_id(ContextId(context_id))
            page = await host.http.get(
                f"/api/v1/contexts/{context_id}/channels/{channel}/messages"
            )
            page.raise_for_status()
            replies = [
                item
                for item in page.json()["messages"]
                if (item["meta"]["reply_parent"] or {}).get("message_id") == message
            ]
    terminal = after.step(step.step_id).terminal
    assert terminal is not None
    assert terminal.failure_origin is StepFailureOrigin.RUNTIME_INTERRUPTED, terminal
    assert terminal.interruption is not None
    assert terminal.interruption.execution.code_began is (boundary == "execute")
    assert len(replies) == 1
    assert after.runs[-1].phase is RunPhase.SUCCEEDED
    if boundary == "execute":
        assert (
            context_shared_root(root, ContextId(context_id)) / "sent"
        ).read_text() == "1"
        assert after.run(run_id).phase is RunPhase.FAILED
        assert after.runs[-1].invocation.recovery_of == run_id
    else:
        assert after.runs[-1].invocation.run_id == run_id
