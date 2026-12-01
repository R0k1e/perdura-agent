"""Public Run contracts around cancellation, failure, recovery, and Handles."""

from __future__ import annotations

import threading
from pathlib import Path
from time import time as current_time

import anyio
import httpx
import pytest
import yaml
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    ProviderRequest,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from helpers.recorded_run import run_and_record
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import (
    KILL_ON_THE_SECOND_REQUEST,
    SandboxKillingInferenceServer,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.channel import ChannelOperation
from perdura.bootstrap import application_host as application_host_module
from perdura.bootstrap import (
    context_execution_composition as context_execution_composition_module,
)
from perdura.bootstrap import context_services as context_services_module
from perdura.infra.config.paths import instance_config_path
from perdura.infra.runtime import instance_lifecycle as instance_lifecycle_module
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    ErrorCategory,
    StepTerminalKind,
)
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalErrorCode,
    ContextGoalStatus,
    IdempotencyKey,
    MessageRequest,
    PublicContextControlRequest,
)
from perdura.sdk import (
    ContextId as PublicContextId,
)
from perdura.sdk._generated.models import ChannelTextMessageData
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.no_dashboard_release_input,
]

_WAIT_FOR_OPERATOR = execute_python_turn(
    "Waiting for an operator message.", "await suspend()"
)
_RETURN = execute_python_turn("Returning from the Run.", "return 'done'")
_REPEATED_AGENT_FAILURE = execute_python_turn(
    "Repeating the same Agent error.",
    'raise ValueError("the same ordinary failure")',
)
_AGENT_CODE_FAILURE = execute_python_turn(
    "Recovering from an Agent error.",
    'raise ValueError("this is an Agent failure, not a runtime loss")',
)
_HOLD_REPLY_HANDLE = execute_python_turn(
    "Holding the inbound reply Handle.",
    """request_mailbox_item = next(
    item for item in me.mailbox[me.step]
    if item.meta["name"] == "communication.message_posted"
)
held_reply_handle = request_mailbox_item.handle
held_reply_anchor = held_reply_handle.reply_to_message_id
await suspend()""",
)
_KILL_SANDBOX = execute_python_turn(
    "Ending this sandbox process.",
    """import os, signal
os.kill(os.getpid(), signal.SIGKILL)""",
)
_REPLY_AFTER_SANDBOX_DEATH = "Reply sent from the restored namespace."
_CANCEL_DEATH_STEP = execute_python_turn(
    "Returning from the turn whose sandbox will be killed after cancellation.",
    "return True",
)
_ESCALATION_MARKER = "native-run-escalation-live-sandbox"
_UNRESPONSIVE_SANDBOX_STEP = execute_python_turn(
    "Keeping the real Run sandbox busy until cancellation escalates.",
    f"""await me.dashboard.send(text={_ESCALATION_MARKER!r})
while True:
    pass""",
)


def _write_runtime_overlay(store_root: Path, runtime: dict[str, object]) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump({"runtime": runtime}, sort_keys=True),
        encoding="utf-8",
    )


class _CancellationGateSandboxKiller(SandboxKillingInferenceServer):
    """Hold the selected provider turn until the public Run cancellation lands.

    Both handoffs are events. Waking the parked Run starts a new sandbox, so
    the second request arrives after a process launch whose duration follows
    the machine's load; only the shared observation backstop bounds them.
    """

    def __init__(self, responses: tuple[object, ...]) -> None:
        super().__init__(responses, kills=KILL_ON_THE_SECOND_REQUEST, hold_seconds=2.0)
        self.second_request_received = threading.Event()
        self.release_kill = threading.Event()

    def _answer_outside_the_script(self, request: ProviderRequest):
        if self.request_count == 2:
            self.second_request_received.set()
            if not self.release_kill.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise AssertionError("cancellation did not release the sandbox kill")
        return None


async def test_public_graceful_cancel_escalates_for_an_unresponsive_live_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "graceful-cancel-escalation"
    execution = StepExecutionConfig(
        runtime_operation_timeout_seconds=120.0,
        compute_stop_grace_seconds=0.05,
    )
    escalation_seconds = execution.cancellation_escalation_seconds
    _write_runtime_overlay(
        store_root,
        {"step_execution": execution.model_dump(mode="json")},
    )
    mutable_wall_time = [current_time()]

    def wall_time() -> float:
        return mutable_wall_time[0]

    # Only the persisted Run clock is advanced. The public Run, supervisor,
    # Python actor, and sandbox all come from the production HTTP app.
    monkeypatch.setattr(application_host_module, "time", wall_time)
    monkeypatch.setattr(context_services_module, "time", wall_time)
    monkeypatch.setattr(context_execution_composition_module, "time", wall_time)
    monkeypatch.setattr(instance_lifecycle_module, "time", wall_time)

    async with scripted_inference(
        store_root, monkeypatch, (_UNRESPONSIVE_SANDBOX_STEP,)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            host = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        goal="escalate graceful cancellation against a live Run sandbox",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey(
                        "run:graceful-cancel-escalation-live-sandbox"
                    ),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                context_id = PublicContextId(started.context_id)
                admitted = await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: bool(current.runs),
                    what="the Context creation to admit its execution",
                )
                run_id = admitted.runs[0].invocation.run_id
                channel_id = ChannelId(started.channel_id)

                await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: any(
                        operation.run_id == run_id
                        and operation.request.name == ChannelOperation.SEND
                        for operation in current.operations.operations
                    )
                    and current.run(run_id).phase is RunPhase.RUNNING
                    and current.active_step(run_id) is not None,
                    what="the live sandbox to post its pre-loop marker",
                    run_id=run_id,
                )
                cancellation_results: list[object] = []
                cancellation_finished = anyio.Event()

                async def request_cancellation() -> None:
                    cancellation_results.append(
                        await client.contexts.cancel(
                            context_id,
                            PublicContextControlRequest(
                                expected_revision=host.services.runtime.resident_state(
                                    RuntimeContextId(started.context_id)
                                ).record.control_revision
                            ),
                            idempotency_key=IdempotencyKey(
                                "cancel:graceful-escalation-live-sandbox"
                            ),
                        )
                    )
                    cancellation_finished.set()

                async with anyio.create_task_group() as cancellation_group:
                    cancellation_group.start_soon(request_cancellation)
                    cancelling_state = await wait_for_context_state(
                        host,
                        context_id=started.context_id,
                        predicate=lambda current: current.run(run_id).phase
                        is RunPhase.CANCELLING,
                        what="the Run to enter graceful cancellation",
                        run_id=run_id,
                    )
                    cancelling = cancelling_state.run(run_id)
                    assert cancelling.transitioned_at is not None

                    mutable_wall_time[0] = (
                        float(cancelling.transitioned_at) + escalation_seconds + 0.01
                    )
                    wake = await client.channels.send_message(
                        context_id,
                        channel_id,
                        MessageRequest(message="Wake the Run cancellation observer."),
                        idempotency_key=IdempotencyKey(
                            "channel:graceful-escalation-wakeup"
                        ),
                    )
                    assert isinstance(wake, Success), wake
                    state = await wait_for_context_state(
                        host,
                        context_id=started.context_id,
                        predicate=lambda current: current.run(run_id).phase
                        is RunPhase.CANCELLED,
                        what="the Run cancellation escalation to settle",
                        run_id=run_id,
                    )
                    await cancellation_finished.wait()
                    assert len(cancellation_results) == 1
                    assert isinstance(cancellation_results[0], Success), (
                        cancellation_results[0]
                    )
                    cancellation_group.cancel_scope.cancel()

    run = state.run(run_id)
    steps = state.steps
    assert run.phase is RunPhase.CANCELLED
    assert run.cancellation_mode is CancellationMode.HARD
    assert run.cancellation_mode_origin is CancellationModeOrigin.ESCALATED
    assert run.system_recovery_restarts == 0
    assert len(steps) == 1, steps
    assert steps[0].terminal is not None
    assert steps[0].terminal.kind is StepTerminalKind.CANCELLED
    assert steps[0].terminal.cancellation_mode is CancellationMode.HARD
    assert (
        steps[0].terminal.cancellation_mode_origin is CancellationModeOrigin.ESCALATED
    )


async def test_graceful_cancel_prevents_recovery_after_sandbox_death(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "cancelled-sandbox-death"
    _write_runtime_overlay(
        store_root,
        {"step_execution": {"max_system_recovery_restarts": 2}},
    )
    inference = _CancellationGateSandboxKiller((_WAIT_FOR_OPERATOR, _CANCEL_DEATH_STEP))
    with inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            host = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        goal="cancel a Run before its sandbox dies",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:cancel-before-sandbox-death"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                admitted = await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: bool(current.runs),
                    what="the Context creation to admit its execution",
                )
                run_id = admitted.runs[0].invocation.run_id
                context_id = PublicContextId(started.context_id)
                channel_id = ChannelId(started.channel_id)
                await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: current.run(run_id).phase
                    is RunPhase.WAITING
                    and len(current.steps_of(run_id)) == 1,
                    what="the first Run Step to suspend before sandbox death",
                    run_id=run_id,
                )
                inbound = await client.channels.send_message(
                    context_id,
                    channel_id,
                    MessageRequest(message="Wake the Step before sandbox death."),
                    idempotency_key=IdempotencyKey("cancel-death:inbound"),
                )
                assert isinstance(inbound, Success), inbound
                second_request_received = await anyio.to_thread.run_sync(
                    inference.second_request_received.wait,
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
                assert second_request_received, (
                    "the second provider request did not arrive"
                )
                current = host.services.runtime.resident_state(
                    RuntimeContextId(started.context_id)
                )
                run_id = current.runs[-1].invocation.run_id

                cancellation_results: list[object] = []
                cancellation_finished = anyio.Event()

                async def request_cancellation() -> None:
                    cancellation_results.append(
                        await client.contexts.cancel(
                            context_id,
                            PublicContextControlRequest(
                                expected_revision=host.services.runtime.resident_state(
                                    RuntimeContextId(started.context_id)
                                ).record.control_revision
                            ),
                            idempotency_key=IdempotencyKey(
                                "cancel:before-sandbox-death"
                            ),
                        )
                    )
                    cancellation_finished.set()

                async with anyio.create_task_group() as cancellation_group:
                    cancellation_group.start_soon(request_cancellation)
                    await wait_for_context_state(
                        host,
                        context_id=started.context_id,
                        predicate=lambda current: current.run(run_id).phase
                        is RunPhase.CANCELLING,
                        what="CANCELLING before the controlled sandbox kill",
                        run_id=run_id,
                    )
                    inference.release_kill.set()
                    state = await wait_for_context_state(
                        host,
                        context_id=started.context_id,
                        predicate=lambda current: current.run(run_id).phase
                        is RunPhase.CANCELLED,
                        what="the cancelled Run to settle after sandbox death",
                        run_id=run_id,
                    )
                    await cancellation_finished.wait()
                    assert len(cancellation_results) == 1
                    assert isinstance(cancellation_results[0], Success), (
                        cancellation_results[0]
                    )
                    cancellation_group.cancel_scope.cancel()

    run = state.run(run_id)
    steps = state.steps
    assert run.phase is RunPhase.CANCELLED
    assert run.system_recovery_restarts == 0
    assert inference.kills == 1
    assert inference.kill_failure is None
    assert len(inference.killed_pids) == 1
    assert len(steps) == 2, steps
    assert {int(step.attempt) for step in steps} == {1}
    terminal_steps = [step for step in steps if step.terminal is not None]
    assert len(terminal_steps) == 2, terminal_steps
    assert terminal_steps[0].terminal.kind is StepTerminalKind.COMPLETED
    killed_step = terminal_steps[1].terminal
    assert killed_step.kind is StepTerminalKind.CANCELLED
    assert killed_step.error is None
    assert killed_step.execution is not None
    assert killed_step.execution.code_began is False
    assert killed_step.cancellation_mode is CancellationMode.GRACEFUL


async def test_public_run_uses_its_configured_no_progress_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "custom-agent-failure-ceiling"
    _write_runtime_overlay(
        store_root,
        {"step_execution": {"max_steps_without_progress": 2}},
    )
    run = await run_and_record(
        store_root,
        monkeypatch,
        # The first failure is a new observation; the next two are not.
        (_REPEATED_AGENT_FAILURE,) * 3,
        task="stop after the configured number of repeated Agent failures",
    )

    steps = run.steps()
    assert run.result.execution_error is not None
    assert run.result.execution_error.code is ContextGoalErrorCode.LIMIT_KILLED, (
        run.result.error
    )
    assert len(steps) == 3, steps
    assert [step.terminal.kind for step in steps if step.terminal is not None] == [
        StepTerminalKind.FAILED
    ] * 3
    assert {int(step.attempt) for step in steps} == {1}
    assert run.state.run(run.run_id).system_recovery_restarts == 0


@pytest.mark.anyio
async def test_agent_code_failure_continues_without_system_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await run_and_record(
        tmp_path / "agent-failure-with-recovery-enabled",
        monkeypatch,
        (_AGENT_CODE_FAILURE, _RETURN),
        task="continue after an ordinary Agent code failure",
    )

    steps = run.steps()
    failed = steps[0].terminal
    assert run.result.status is ContextGoalStatus.RETURNED, run.result.error
    assert len(steps) == 2, steps
    assert failed is not None
    assert failed.kind is StepTerminalKind.FAILED
    assert failed.error is not None
    assert failed.error.category is not ErrorCategory.SANDBOX_FAILED
    assert {int(step.attempt) for step in steps} == {1}
    assert run.state.run(run.run_id).system_recovery_restarts == 0


async def test_reply_handle_survives_sandbox_death_and_replies_after_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "reply-handle-sandbox-death"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _WAIT_FOR_OPERATOR,
            _HOLD_REPLY_HANDLE,
            _KILL_SANDBOX,
            execute_python_turn(
                "Replying with the Handle restored from the recovery mailbox.",
                f"""recovery_mailbox_item = next(
    item for item in me.mailbox[1]
    if item.meta["name"] == "communication.message_posted"
)
recovered_reply_handle = recovery_mailbox_item.handle
receipt = await recovered_reply_handle.reply({_REPLY_AFTER_SANDBOX_DEATH!r})
return True""",
            ),
        ),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            host = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        goal="restore an anchored reply Handle after sandbox death",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:reply-handle-after-death"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                admitted = await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: bool(current.runs),
                    what="the Context creation to admit its execution",
                )
                run_id = admitted.runs[0].invocation.run_id

                await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: current.run(run_id).phase
                    is RunPhase.WAITING
                    and len(current.steps_of(run_id)) == 1,
                    what="the initial Run Step to suspend",
                    run_id=run_id,
                )
                inbound = await client.channels.send_message(
                    PublicContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(
                        message="Bind a reply Handle before the sandbox dies."
                    ),
                    idempotency_key=IdempotencyKey("reply-handle-death-inbound"),
                )
                assert isinstance(inbound, Success), inbound
                inbound_message_id = str(inbound.unwrap().message_id)

                await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: current.runs[-1].phase is RunPhase.WAITING
                    and len(current.steps) == 2,
                    what="the Run Step holding the inbound reply Handle to suspend",
                    run_id=run_id,
                )
                wake = await client.channels.send_message(
                    PublicContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(
                        message="Wake the Handle-holding Run Step for sandbox death."
                    ),
                    idempotency_key=IdempotencyKey("reply-handle-death-second-inbound"),
                )
                assert isinstance(wake, Success), wake

                state = await wait_for_context_state(
                    host,
                    context_id=started.context_id,
                    predicate=lambda current: current.record.goal_outcome is not None,
                    what="the Run to reply after its sandbox is recovered",
                    run_id=run_id,
                )
                result = await client.contexts.completion(
                    PublicContextId(started.context_id)
                )
                assert isinstance(result, Success), result
                messages_result = await client.channels.list_messages(
                    PublicContextId(started.context_id),
                    ChannelId(started.channel_id),
                    limit=200,
                )

    run = state.runs[-1]
    steps = state.steps
    assert result.unwrap().status is ContextGoalStatus.RETURNED
    assert run.phase is RunPhase.SUCCEEDED
    assert run.system_recovery_restarts == 0
    assert len(steps) == 4, steps
    assert steps[2].terminal is not None
    assert steps[2].terminal.error is not None
    assert steps[2].terminal.error.category is ErrorCategory.SANDBOX_FAILED
    assert {int(step.attempt) for step in steps} == {1}
    assert isinstance(messages_result, Success), messages_result
    replies = [
        message
        for message in messages_result.unwrap().messages
        if isinstance(message.data, ChannelTextMessageData)
        and message.data.text == _REPLY_AFTER_SANDBOX_DEATH
    ]
    assert len(replies) == 1, replies
    assert replies[0].meta.reply_parent is not None
    assert replies[0].meta.reply_parent.message_id == inbound_message_id
