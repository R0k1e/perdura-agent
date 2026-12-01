"""The public timer/message wait path wakes an owner that re-observes state."""

from __future__ import annotations

import asyncio
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import wait_for_context_result
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonValue
from perdura.abi.plugin.events import FireEventTimer
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.run_work_operations import (
    PreparedWorkOperation,
    RunWorkOperations,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.kernel.messaging.message_log import CommandCommitReceipt
from perdura.primitive.identities import CommandId
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalResult,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_WAIT_SECONDS = 2.0
_WAKE_TEXT = "reobserve after the timer"
# A recursion limit the sandbox would not otherwise hold: neither the
# interpreter default (1000) nor the one cel-python's Environment writes (2500).
_STEP_RECURSION_LIMIT = 1237


# KEEP: named_wake — wait Handle readiness parks; the next Provider turn is a new Step.
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds timer subscription, Work observation and recursion-limit probes; interpolated delay, text and integer limit are fixture values, with no dependency installation.",
)
def _build_register_and_suspend() -> ExecutePythonTurn:
    return execute_python_turn(
        "Register a bounded observation wake and suspend.",
        f"""subscriptions_before = await events.list_subscriptions()
wake_subscription = await events.subscribe(
    source=events.source.timer.after({_WAIT_SECONDS!r}),
    action=events.action.msg(text={_WAKE_TEXT!r}),
)
subscriptions_after_registration = await events.list_subscriptions()
observation_work = await work.create(
    goal="reobserve the source after the bounded wake",
    refs=[me.mailbox[0][0]],
    done_when=["the source was reobserved after the bounded wake"],
)
await observation_work.start()
# The Step sets its own recursion limit before a wait whose cel_condition the
# sandbox compiles; the limit it reads afterwards is the one it set.
import sys
sys.setrecursionlimit({_STEP_RECURSION_LIMIT!r})
# MBX-012 refuses a message condition that does not read `message`; the
# subscription handle itself is the authoritative wait identity.
try:
    await observation_work.wait(cel_condition="event.fired", timeout=3.0)
    unread_message_refusal = None
except ValueError as refusal:
    unread_message_refusal = str(refusal)
recursion_limit_after_cel_wait = sys.getrecursionlimit()
registration = await observation_work.wait(wake_subscription, timeout=3.0)
await suspend()""",
    )


_REGISTER_AND_SUSPEND = _build_register_and_suspend()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds only the fixed reobservation JSON report write without finishing the Goal; no caller code, installation or launch environment is accepted.",
)
def _write_reobservation_report() -> str:
    return written_report_return("reobserved", return_value=None).removesuffix(
        "return\n"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds this fixed observation, lifecycle completion and report program; no caller code, installation or launch environment is accepted.",
)
def _reobserve_and_complete_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Re-observe the source after the timer wake.",
        'subscriptions_after_wake = await events.list_subscriptions()\nafter_wake = await observation_work.withdraw()\nwait_after_wake = after_wake.get("wait")\ncompleted = await observation_work.complete()\nwork_phase_after_completion = completed["phase"]\nreobserved = {\n    "baseline_subscription_count": len(subscriptions_before),\n    "registered_subscription_count": len(subscriptions_after_registration),\n    "wake_subscription_id": wake_subscription.subscription_id,\n    "wake_subscription_status_after_wake": next(\n        item["status"]\n        for item in subscriptions_after_wake\n        if item["subscription_id"] == wake_subscription.subscription_id\n    ),\n    "wake_subscription_fire_count": next(\n        item["fire_count"]\n        for item in subscriptions_after_wake\n        if item["subscription_id"] == wake_subscription.subscription_id\n    ),\n    "unread_message_refusal": unread_message_refusal,\n    "recursion_limit_after_cel_wait": recursion_limit_after_cel_wait,\n    "registration": registration,\n    "wait_after_wake": wait_after_wake,\n    "phase": work_phase_after_completion,\n}'
        + "\n"
        + _write_reobservation_report(),
    )


_REOBSERVE_AND_COMPLETE = _reobserve_and_complete_program()

# Return the completed Work's observations after the fresh execution records them.
_RETURN_REOBSERVATION = execute_python_turn(
    "Return the observation made by the resumed Step.",
    "return True",
)


async def _run(client: Client, store_root: Path) -> ContextGoalResult:
    created = await client.contexts.create(
        ContextCreateRequest(
            goal="reobserve a query-only source after a timer wake",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:observation-wait-public-lifecycle"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_context_result(
        client, ContextId(created.unwrap().context_id)
    )
    if not isinstance(result, Success):
        snapshot = await read_test_context_state(
            store_root, RuntimeContextId(created.unwrap().context_id)
        )
        raise AssertionError(
            (
                result,
                [(run.phase.value, repr(run.error)) for run in snapshot.runs],
                [
                    (
                        str(operation.request.name),
                        operation.phase.value,
                        repr(operation.error),
                    )
                    for operation in snapshot.operations.operations
                ],
                [repr(step.terminal) for step in snapshot.steps],
            )
        )
    return result.unwrap()


@pytest.mark.anyio
async def test_timer_message_wait_wakes_owner_for_fresh_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _exercise_timer_message_wait(tmp_path, monkeypatch)


@pytest.mark.anyio
async def test_a_wait_registration_can_outlive_its_provider_ceiling_during_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_read = ContextSupervisor.read_command_receipt
    admission_held = anyio.Event()

    async def hold_registration_receipt(
        supervisor: ContextSupervisor,
        context_id: RuntimeContextId,
        command_id: CommandId,
    ) -> CommandCommitReceipt | None:
        if str(command_id).endswith(":work.register_wait"):
            admission_held.set()
            release = anyio.Event()
            # The provider guard is already running before admission starts.
            # Release at its declared class interval, so this real database
            # admission cannot fit inside that earlier provider deadline.
            ceiling_seconds = SyscallCeiling.INLINE.seconds
            assert ceiling_seconds is not None
            timer = asyncio.get_running_loop().call_later(ceiling_seconds, release.set)
            try:
                await release.wait()
            finally:
                timer.cancel()
        return await original_read(supervisor, context_id, command_id)

    monkeypatch.setattr(
        ContextSupervisor, "read_command_receipt", hold_registration_receipt
    )
    await _exercise_timer_message_wait(tmp_path, monkeypatch)
    assert admission_held.is_set()


async def _exercise_timer_message_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wait_registered = anyio.Event()
    original_submit = ContextHostRuntime.submit
    original_execute = RunWorkOperations.execute_prepared

    async def fire_after_registration(runtime, context_id, command, **arguments):
        if isinstance(command.data, FireEventTimer):
            await wait_registered.wait()
            command = command.model_copy(
                update={
                    "data": command.data.model_copy(
                        update={"fired_at": runtime.command_time()}
                    ),
                }
            )
        return await original_submit(runtime, context_id, command, **arguments)

    async def release_registered_timer(
        operations: RunWorkOperations,
        prepared: PreparedWorkOperation,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        result = await original_execute(operations, prepared, ctx)
        if prepared.operation is WorkOperation.REGISTER_WAIT:
            wait_registered.set()
        return result

    monkeypatch.setattr(ContextHostRuntime, "submit", fire_after_registration)
    monkeypatch.setattr(RunWorkOperations, "execute_prepared", release_registered_timer)
    store_root = tmp_path / "instance"
    try:
        await _assert_timer_message_wait(store_root, monkeypatch, wait_registered)
    finally:
        wait_registered.set()


async def _assert_timer_message_wait(
    store_root: Path, monkeypatch: pytest.MonkeyPatch, wait_registered: anyio.Event
) -> None:
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            OBSERVE_INPUT_PROGRAM,
            _REGISTER_AND_SUSPEND,
            _REOBSERVE_AND_COMPLETE,
            _RETURN_REOBSERVATION,
        ),
    ) as inference:
        async with open_test_http_client(store_root) as client:
            try:
                run = await _run(client, store_root)
            finally:
                # Release before Host cleanup even when the public Run fails.
                wait_registered.set()

            assert run.status is ContextGoalStatus.RETURNED, run.error
            assert inference.request_count == 1 + 3

            report = await read_written_json_object(
                store_root,
                ContextId(run.context_id),
                context="observation wait reobservation",
                step_index=2,
            )
            baseline_subscription_count = report["baseline_subscription_count"]
            assert isinstance(baseline_subscription_count, int)
            assert baseline_subscription_count >= 1
            assert report["registered_subscription_count"] == (
                baseline_subscription_count + 1
            )
            assert report["wake_subscription_status_after_wake"] == "exhausted"
            assert report["wake_subscription_fire_count"] == 1
            unread_message_refusal = report["unread_message_refusal"]
            assert isinstance(unread_message_refusal, str)
            assert report["recursion_limit_after_cel_wait"] == _STEP_RECURSION_LIMIT
            assert report["wait_after_wake"] is None
            assert report["phase"] == "completed"

            context_id = ContextId(run.context_id)
            steps = await read_test_context_steps(store_root, context_id)
            assert len(steps) == 1 + 3, steps

            contexts = [
                await read_test_context_step_context(
                    store_root, context_id, step.step_id
                )
                for step in steps
            ]
            state = await read_test_context_state(
                store_root, RuntimeContextId(run.context_id)
            )
            first_execution = state.run(steps[0].run_id)
            woken_execution = state.run(steps[2].run_id)
            assert first_execution.phase is RunPhase.WAITING
            assert woken_execution.phase is RunPhase.SUCCEEDED
            assert (
                first_execution.invocation.run_id != woken_execution.invocation.run_id
            )
            assert [step.run_id for step in steps] == [
                first_execution.invocation.run_id,
                first_execution.invocation.run_id,
                woken_execution.invocation.run_id,
                woken_execution.invocation.run_id,
            ]
            assert [step.step_seq for step in steps] == list(range(4))
            changed_lines = [
                line
                for frame in state.inbox.frames_named(CONTEXT_CHANGED)
                for line in ContextChanged.model_validate(frame.payload).lines
                if isinstance(line, WorkChangeLine)
            ]
            resolutions = [
                line
                for line in changed_lines
                if line.transition is WorkChangeTransition.WAIT_RESOLVED
                and line.wake_reason is WorkWaitWakeReason.MATCHING_MESSAGE
            ]
            assert len(resolutions) == 1, changed_lines
            resolution = resolutions[0]
            assert resolution.work_item_id is not None
            assert resolution.registration_id is not None
            assert resolution.owner_context_id == RuntimeContextId(run.context_id)
            assert (
                state.work.require(resolution.work_item_id).phase.value == "completed"
            )
            # MBT-003-FIRED-NOTICE-CARRIES-TEXT: the owner reads the fire's text under
            # the name it wrote it with.
            fired_notices = [
                item.message.data
                for context in contexts
                if context.mailbox_items is not None
                for item in context.mailbox_items
                if item.message.meta.name == "event.fired"
            ]
            assert woken_execution.invocation.wake_message_id in {
                item.message.meta.message_id
                for context in contexts
                for item in context.mailbox_items or ()
                if item.message.meta.name == "event.fired"
            }
            assert (report["wake_subscription_id"], _WAKE_TEXT) in [
                (notice["subscription_id"], notice["text"]) for notice in fired_notices
            ], fired_notices


pytestmark = pytest.mark.contract_family("runtime.mailbox")
