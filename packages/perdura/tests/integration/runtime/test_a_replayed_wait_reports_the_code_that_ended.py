"""A replayed code call reports the CodeRun that ended while the Host stopped.

An inference waits on its code when the Host stops. The stop interrupts the
code, also code whose process was still opening. When the next start replays the
inference, the call's result says the code ended interrupted, never that it still
runs in the background, and no other inference is asked to read it.
"""

import errno
import json
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from enum import StrEnum
from functools import partial
from pathlib import Path

import anyio
import pytest
from anyio import TASK_STATUS_IGNORED
from anyio.abc import TaskStatus
from helpers.context_view import view_context
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.observability import ContextOwnerFailure, ContextUnavailableCause
from perdura.abi.plugin.provider_stream_liveness import wait_for_provider_stop
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.inbox import scheduler
from perdura.infra.inbox.scheduler import ContextLanes
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.runtime.code_residency_pool import CodeResidencyPool
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.code_run_definitions import CLAIM_CODE_RUN, SETTLE_CODE_RUN
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RUNS_ON = """import asyncio
(me.agentdir / "runs").touch()
await asyncio.Event().wait()"""


def _code_results(payload: object) -> list[dict[str, object]]:
    """Every code tool result one provider request carries."""

    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    results: list[dict[str, object]] = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "tool":
            content = message.get("content")
            assert isinstance(content, str)
            body = json.loads(content)
            assert isinstance(body, dict)
            results.append(body)
    return results


class _Opening(StrEnum):
    """How the process of the code opens in the Host that stops."""

    IN_TIME = "in time"
    NOT_BEGUN = "the code is claimed and nothing opens yet"
    FAILS = "fails once the Host stops"
    HANGS = "is still opening when the Host is gone"
    WAITS = "waits for its next try, the store refusing even its end"


@pytest.mark.parametrize("opening", _Opening, ids=lambda opening: opening.name.lower())
async def test_a_replayed_wait_reports_its_interrupted_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opening: _Opening
) -> None:
    root = tmp_path / "instance"
    runs = opening is _Opening.IN_TIME
    hold = CodeResidencyPool.hold
    submit = ContextSupervisor.submit
    stop = ContextLanes.stop
    run = ContextLanes.run
    stopping = anyio.Event()
    waits = anyio.Event()

    async def stops(lanes: ContextLanes, *, abandon_reconcile: bool = False) -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(partial(stop, lanes, abandon_reconcile=abandon_reconcile))
            await anyio.lowlevel.checkpoint()
            stopping.set()

    async def claimed(
        contexts: ContextSupervisor,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        receipt = await submit(contexts, context_id, command, deadline=deadline)
        if command.name == CLAIM_CODE_RUN:
            await stopping.wait()
        return receipt

    @asynccontextmanager
    async def held(pool: CodeResidencyPool, owner: ContextId) -> AsyncIterator[None]:
        await wait_for_provider_stop(math.inf)
        if opening is _Opening.HANGS:
            await anyio.sleep_forever()
        raise RuntimeError("The process could not open")
        yield

    @asynccontextmanager
    async def full(pool: CodeResidencyPool, owner: ContextId) -> AsyncIterator[None]:
        raise OSError(errno.ENOSPC, "No space left on device")
        yield

    async def refused(
        contexts: ContextSupervisor,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if command.name == SETTLE_CODE_RUN:
            raise ContextRuntimeUnavailableError(
                context_id,
                cause=ContextUnavailableCause.OWNER_FAILED,
                failure=ContextOwnerFailure.DISK_FULL,
            )
        return await submit(contexts, context_id, command, deadline=deadline)

    async def ends(
        lanes: ContextLanes, *, task_status: TaskStatus[None] = TASK_STATUS_IGNORED
    ) -> None:
        try:
            await run(lanes, task_status=task_status)
        finally:
            waits.set()

    if opening is _Opening.WAITS:
        monkeypatch.setattr(CodeResidencyPool, "hold", full)
        monkeypatch.setattr(ContextSupervisor, "submit", refused)
        monkeypatch.setattr(ContextLanes, "run", ends)
        monkeypatch.setattr(scheduler, "TRY_AGAIN_SECONDS", math.inf)
    elif opening is _Opening.NOT_BEGUN:
        monkeypatch.setattr(ContextSupervisor, "submit", claimed)
        monkeypatch.setattr(ContextLanes, "stop", stops)
    elif not runs:
        monkeypatch.setattr(CodeResidencyPool, "hold", held)
    first = (code_tool_turn("Run the long job.", _RUNS_ON, wait=600.0),)
    async with scripted_inference(root, monkeypatch, first):
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start the long job")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.running_code)
                and state.active_inference is not None,
                what="the inference to wait on its running code",
            )
            if opening is _Opening.WAITS:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await waits.wait()
            if runs:
                started = context_shared_root(root, ContextId(context)) / "runs"
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    while not started.exists():
                        await anyio.sleep(0.05)
    monkeypatch.setattr(ContextSupervisor, "submit", submit)
    monkeypatch.setattr(CodeResidencyPool, "hold", hold)
    monkeypatch.setattr(ContextLanes, "run", run)
    replies = ("The job stopped with the Host.", "Never asked.")
    async with scripted_inference(root, monkeypatch, replies) as inference:
        async with open_lane_host(root) as host:
            await view_context(
                host_server_state(host.app).services.runtime, ContextId(context)
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_run_ends)
                and state.active_inference is None
                and inference.request_count > 0,
                what="the replayed inference to end",
            )
            assert len(state.inferences) == 1
            (settled,) = state.code_run_ends
            assert settled.outcome is CodeRunOutcome.INTERRUPTED
            # Only the Host that opened the process knows that nothing ran. The
            # next one finds a bare claim, whose code may have had effects.
            told = opening is not _Opening.WAITS
            assert settled.stopped_by_host is told
            assert settled.started is (runs or not told)
            assert settled.claimed_inline and not settled.wakes
            (result,) = _code_results(inference.received_payloads[0])
            assert result["code_run_id"] == str(settled.claim.code_run_id)
            assert result["outcome"] == "interrupted"
            assert result["detail"] == (
                "The Host stopped while this CodeRun ran"
                if runs or not told
                else "The Host stopped before this code started"
            )
