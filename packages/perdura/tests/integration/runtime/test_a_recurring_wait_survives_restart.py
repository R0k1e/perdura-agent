"""A same-Step recurring wait and Channel reply stay available across Host restart."""

from collections.abc import Iterator
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.work_operations import WorkRequest
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.state import ContextState
from perdura.sdk import (
    ChannelId,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_PARK_FOR_THE_REQUESTER = execute_python_turn(
    "Wait for the requester message.",
    "await suspend()",
)
_SAVE_THE_RECURRING_WAIT = execute_python_turn(
    "Save a recurring wait and reply.",
    """inbound = next(item for item in me.mailbox[me.step] if hasattr(item, "reply"))
item = await work.create(
    "Check daily",
    refs=[inbound],
    done_when=["the daily check ran"],
)
await item.start()
subscription = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=3),
    action=events.action.msg(text="daily check"),
)
await item.wait(subscription)
await inbound.reply("Saved the daily check.")
await suspend()""",
)


def _waiting_with_registered_wait(snapshot: ContextState) -> bool:
    """Every Run parked by a settled Step, after the request's Step, holding the wait.

    The goal Run's own park and a wait registered while the request's Step is
    still running are not this park: the reply and suspend that follow the
    registration settle the wait at that Step's exit. It reads current state,
    which a restarted Context opens with.
    """

    failed = tuple(run for run in snapshot.runs if run.phase is RunPhase.FAILED)
    if failed:
        raise AssertionError(f"a Run failed before parking: {failed!r}")
    return (
        snapshot.next_step_seq() > 1
        and not snapshot.has_active_step()
        and all(run.phase is RunPhase.WAITING for run in snapshot.runs)
        and any(item.active_wait is not None for item in snapshot.work.items)
    )


@pytest.fixture(params=[False, True], ids=["uncontended", "slow-local-commit"])
def slow_wait_registration(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Hold the wait registration's own provider work past one second.

    On a loaded Host the event loop alone takes that long to run a local
    commit. The delay is inside the provider, after admission, so it is the
    call's own time and no runtime record exclusion applies.
    """

    if not request.param:
        yield
        return
    original_prepare = RunOwnedOperationExecutor.prepare_work
    inline_seconds = SyscallCeiling.INLINE.seconds
    assert inline_seconds is not None

    async def slow_prepare(
        executor: RunOwnedOperationExecutor,
        operation: WorkOperation,
        request: WorkRequest,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        prepared = await original_prepare(executor, operation, request, ctx)
        if operation is not WorkOperation.REGISTER_WAIT:
            return prepared

        async def delayed(_request, execution):
            await anyio.sleep(inline_seconds + 1.0)
            return await prepared.invoke(execution)

        return PreparedEffect(
            provider_input=prepared.provider_input,
            _execute=delayed,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            target_evidence=prepared.target_evidence,
        )

    monkeypatch.setattr(RunOwnedOperationExecutor, "prepare_work", slow_prepare)
    yield


async def test_a_recurring_wait_and_reply_survive_host_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slow_wait_registration: None,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_PARK_FOR_THE_REQUESTER, _SAVE_THE_RECURRING_WAIT),
    ) as inference:
        async with open_lane_host(store_root) as host:
            started_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Set up a recurring daily check and wait for it",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("recurring-wait-survives-restart"),
            )
            assert isinstance(started_result, Success), started_result
            started = started_result.unwrap()
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=started.context_id,
                predicate=lambda snapshot: any(
                    run.phase is RunPhase.WAITING for run in snapshot.runs
                ),
                what="the first Step to park for the requester",
            )
            sent = await host.sdk.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message="Set up the daily check now."),
                idempotency_key=IdempotencyKey("recurring-wait-survives-restart-ask"),
            )
            assert isinstance(sent, Success), sent
            parked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=started.context_id,
                predicate=_waiting_with_registered_wait,
                what="the recurring wait to park after the reply",
            )
            progress = await host.http.get(
                f"/ui-api/v1/contexts/{started.context_id}/progress"
            )
            assert progress.status_code == 200, progress.text
            assert any(run.phase is RunPhase.WAITING for run in parked.runs)
        async with open_lane_host(store_root) as reopened:
            recovered = await wait_for_context_state(
                host_server_state(reopened.app),
                context_id=started.context_id,
                predicate=_waiting_with_registered_wait,
                what="the recurring wait to remain parked after Host restart",
            )
            progress = await reopened.http.get(
                f"/ui-api/v1/contexts/{started.context_id}/progress"
            )
            assert progress.status_code == 200, progress.text
            assert any(run.phase is RunPhase.WAITING for run in recovered.runs)
            assert any(item.active_wait is not None for item in recovered.work.items)
        assert inference.request_count == 2
