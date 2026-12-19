"""Native Run evidence for Step admission, settlement, and recovery.

Adjacent native tests preserve these retired assertions from the former
Job/Task suite:

* ``test_a_dead_sandbox_states_how_it_died.py`` --
  ``test_a_dead_sandbox_states_its_signal_and_a_deadline_kill_its_bound``
  preserves sandbox-death and deadline classification, printed output, and
  continuation; and ``test_deaths_by_different_signals_are_one_signature``
  preserves the no-progress limit;
* ``test_a_step_that_ran_no_code_did_not_happen.py`` --
  ``test_a_step_interrupted_after_its_code_began_settles_failed_with_a_known_position``
  preserves durable unknown-operation evidence;
* ``test_codex_retry_cancelling_step_settlement.py`` --
  ``test_exhausted_codex_failure_settles_cancelling_step_once_after_response_loss``
  preserves one native cancelling-Run settlement after a lost reply;
* ``test_held_mailbox_reply_handle.py`` --
  ``test_a_held_mailbox_reply_handle_still_replies_one_step_later`` preserves
  a reply Handle across a Step boundary.

This module keeps public Run checks without those exact replacements: a Step
is committed before sandbox provisioning, a running Step that hits its compute
deadline retains terminal output and runtime evidence, and a pre-decision
sandbox boot failure lets the same Run continue without quarantining its
Context.

The former suite's assertions for graceful-cancellation escalation during an
unresponsive live Step, cancellation suppressing recovery after sandbox death,
a custom consecutive-failure ceiling, agent-code failure suppressing system
recovery, and a reply Handle surviving a sandbox death are not represented by
the cited tests. The native Run migration does not claim those narrower
behaviors are covered.
"""

from __future__ import annotations

import socket
import time
from pathlib import Path

import anyio
import httpx
import pytest
import yaml
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.recorded_run import run_and_record
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.config.paths import instance_config_path
from perdura.infra.process.process_liveness import process_identity_still_alive
from perdura.infra.runtime.execution.task_environment import TaskEnvironmentManager
from perdura.infra.runtime.sandbox import process as sandbox_process
from perdura.infra.runtime.sandbox.bootstrap_view import BootstrapViewObservation
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.execution.models import ErrorCategory, StepTerminalKind
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.primitive.identities import ContextId, RunId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

# The compute deadline and the grace before the kill, set through the Instance
# Step-execution settings production reads. Every Step's code makes a call at
# its start, so the deadline stays above the reserve plus the minimum a call
# needs to run at all inside a Step (`syscall_budget`, 6 s together).
_OPERATION_TIMEOUT_SECONDS = 8.5
_STOP_GRACE_SECONDS = 1.0
_PRINTED_BEFORE_DEADLINE = "native-run-step-printed-before-deadline"

_OUTLASTS_THE_DEADLINE = execute_python_turn(
    "Print and compute beyond the admitted code deadline.",
    f"""import sys
print({_PRINTED_BEFORE_DEADLINE!r})
sys.stdout.flush()
while True:
    try:
        while True:
            pass
    except BaseException:
        pass""",
)
_RETURN_AFTER_DEADLINE = execute_python_turn(
    "Return after the timed-out Step settles.", 'return "recovered"'
)
_RETURN = execute_python_turn("Return from the Run.", 'return "reachable"')

_ISOLATED_BOOTSTRAP_ENTRY = "isolated_bootstrap.py"
# After the spawn owner exports its kernel view. Exit 78 is the sealed-runtime
# import failure, which settles as an unavailable environment rather than a
# recoverable sandbox death.
_BOOT_FAILURE_EXIT_CODE = 17


def _post_export_failure_root(workdir: Path) -> Path:
    """Plant a bootstrap that runs only after the isolated entry exports its view."""

    root = workdir / ".predecision-boot-failure"
    package = root
    for part in ("perdura", "infra", "runtime", "sandbox"):
        package = package / part
        package.mkdir(parents=True, exist_ok=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "bootstrap.py").write_text(
        f"raise SystemExit({_BOOT_FAILURE_EXIT_CODE})\n",
        encoding="utf-8",
    )
    return root


def _command_with_post_export_failure(command: list[str], workdir: Path) -> list[str]:
    entry_indexes = [
        index
        for index, argument in enumerate(command)
        if Path(argument).name == _ISOLATED_BOOTSTRAP_ENTRY
    ]
    if len(entry_indexes) != 1:
        raise AssertionError(
            "the sandbox command does not name its isolated bootstrap entry once"
        )
    runtime_index = entry_indexes[0] + 1
    if runtime_index >= len(command) or not Path(command[runtime_index]).is_absolute():
        raise AssertionError(
            "the sandbox command does not carry its sealed runtime root"
        )
    failure_root = _post_export_failure_root(workdir)
    if not failure_root.is_relative_to(workdir) or not failure_root.is_absolute():
        raise AssertionError(
            "the post-export failure root is outside the sandbox workdir"
        )
    failing = list(command)
    failing[runtime_index] = str(failure_root)
    return failing


class _FirstSandboxBootFailure:
    """Fail the first real bootstrap after it proves it is the spawn owner.

    The isolated entry exports its kernel view before it imports the sealed
    runtime. A command that exits before that export has no spawn identity
    left for the Host to check. The first command keeps the real isolated
    entry and points the post-export import at a module that exits before
    the transport connects. Later spawns keep the real runtime.
    """

    def __init__(self) -> None:
        self.spawn_count = 0
        self.failed_spawns: list[int] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        original = sandbox_process.build_subprocess_cmd

        async def patched(*, workdir: Path, **arguments) -> list[str]:
            self.spawn_count += 1
            command = await original(workdir=workdir, **arguments)
            if self.spawn_count != 1:
                return command
            self.failed_spawns.append(self.spawn_count)
            return _command_with_post_export_failure(command, workdir)

        monkeypatch.setattr(sandbox_process, "build_subprocess_cmd", patched)


def _write_runtime_overlay(
    store_root: Path,
    *,
    operation_timeout_seconds: float,
) -> None:
    store_root.mkdir(parents=True, exist_ok=True)
    instance_config_path(store_root).write_text(
        yaml.safe_dump(
            {
                "runtime": {
                    "step_execution": {
                        "runtime_operation_timeout_seconds": operation_timeout_seconds,
                        "compute_stop_grace_seconds": _STOP_GRACE_SECONDS,
                        "decision_phase_timeout_seconds": 60.0,
                    }
                }
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )


@pytest.mark.anyio
async def test_public_run_commits_its_step_before_runtime_provisioning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "run-step-before-provisioning"
    runtime_holder = []
    context_holder: list[ContextId] = []
    run_holder: list[RunId] = []
    active_step_seen_at_provisioning: list[bool] = []
    run_bound = anyio.Event()

    async def blocked_environment(
        self: TaskEnvironmentManager,
        *,
        context_id: ContextId,
        shared_dir: Path,
    ) -> None:
        del self, shared_dir
        await run_bound.wait()
        if (
            len(runtime_holder) != 1
            or context_holder != [context_id]
            or len(run_holder) != 1
        ):
            raise AssertionError(
                "The native runtime observation owner was not bound before provisioning"
            )
        snapshot = runtime_holder[0].resident_state(context_holder[0])
        active_step_seen_at_provisioning.append(
            snapshot.active_step(run_holder[0]) is not None
        )
        raise RuntimeError("controlled Python-environment provisioning failure")

    monkeypatch.setattr(TaskEnvironmentManager, "ensure", blocked_environment)
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        host = host_server_state(app)
        runtime_holder.append(host.services.runtime)
        async with Client.connect(
            "http://perdura.test",
            transport=httpx.ASGITransport(app=app),
            token=http_app_token(app),
        ) as client:
            started_result = await client.contexts.create(
                ContextCreateRequest(
                    instructions="verify Step admission precedes Python provisioning",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("run:step-before-provisioning"),
            )
            assert isinstance(started_result, Success), started_result
            started = started_result.unwrap()
            context_id = ContextId(started.context_id)
            started_snapshot = await wait_for_context_state(
                host,
                context_id=str(context_id),
                predicate=lambda current: bool(current.steps),
                what="the Context's first committed Step",
            )
            run_id = started_snapshot.steps[0].run_id
            context_holder.append(context_id)
            run_holder.append(run_id)
            run_bound.set()
            snapshot = await wait_for_context_state(
                host,
                context_id=str(context_id),
                predicate=lambda current: current.run(run_id).phase
                in {RunPhase.FAILED, RunPhase.SUCCEEDED, RunPhase.CANCELLED},
                what="the Run to settle after controlled provisioning failure",
                run_id=run_id,
            )

    assert active_step_seen_at_provisioning == [True]
    assert len(snapshot.steps_of(run_id)) == 1
    step = snapshot.steps_of(run_id)[0]
    assert step.terminal is not None
    assert step.terminal_message_id is not None
    assert step.started_message_id is not None


@pytest.mark.anyio
async def test_a_started_step_settles_after_its_compute_deadline_with_recorded_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "started-step-deadline-settlement"
    _write_runtime_overlay(
        store_root,
        operation_timeout_seconds=_OPERATION_TIMEOUT_SECONDS,
    )
    run = await run_and_record(
        store_root,
        monkeypatch,
        (_OUTLASTS_THE_DEADLINE, _RETURN_AFTER_DEADLINE),
        task="settle one started Step after its code deadline",
    )

    assert context_execution_status(run.result.state) is ContextExecutionStatus.IDLE, (
        run.result.error
    )
    steps = run.steps()
    assert len(steps) == 2, steps
    timed_out, returned = steps
    assert (timed_out.context_id, timed_out.run_id) == (run.context_id, run.run_id)
    assert timed_out.terminal is not None
    assert timed_out.terminal.kind is StepTerminalKind.FAILED
    assert timed_out.terminal.error is not None
    assert timed_out.terminal.error.category is ErrorCategory.RESOURCE_EXHAUSTED
    assert timed_out.terminal_message_id is not None
    assert timed_out.execution is not None
    assert _PRINTED_BEFORE_DEADLINE in timed_out.execution.text_output.display
    recorded_runtime = timed_out.execution.runtime_context.decode()
    assert (
        recorded_runtime.context_id,
        recorded_runtime.run_id,
        recorded_runtime.step_id,
    ) == (run.context_id, run.run_id, timed_out.step_id)
    assert returned.terminal is not None
    assert returned.terminal.kind is StepTerminalKind.COMPLETED


@pytest.mark.anyio
async def test_predecision_sandbox_boot_failure_continues_the_native_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _assert_predecision_boot_failure_continues(tmp_path, monkeypatch)


@pytest.mark.anyio
async def test_a_boot_exit_before_view_publication_continues_the_native_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Host reaches view publication only after the acknowledged child exited."""
    acknowledge = sandbox_process.acknowledge_bootstrap_view
    held: list[bool] = []

    def acknowledge_then_outlive_the_child(
        channel: socket.socket, observation: BootstrapViewObservation
    ) -> None:
        acknowledge(channel, observation)
        if held:
            return
        held.append(True)
        deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
        while process_identity_still_alive(observation.spawn):
            if time.monotonic() > deadline:
                raise AssertionError("the acknowledged failing child never exited")
            time.sleep(0.01)

    monkeypatch.setattr(
        sandbox_process,
        "acknowledge_bootstrap_view",
        acknowledge_then_outlive_the_child,
    )
    await _assert_predecision_boot_failure_continues(tmp_path, monkeypatch)
    assert held == [True]


async def _assert_predecision_boot_failure_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "predecision-sandbox-boot-failure"
    _write_runtime_overlay(
        store_root,
        operation_timeout_seconds=600.0,
    )
    injector = _FirstSandboxBootFailure()
    injector.install(monkeypatch)
    async with scripted_inference(store_root, monkeypatch, (_RETURN,)):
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
                        instructions="recover from a sandbox that failed before inference",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey(
                        "run:predecision-sandbox-boot-failure"
                    ),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                context_id = ContextId(started.context_id)
                completed = await wait_for_context_completion(
                    client, SdkContextId(started.context_id)
                )
                assert isinstance(completed, Success), completed
                snapshot = host.services.runtime.resident_state(context_id)

    assert injector.failed_spawns == [1]
    steps = snapshot.steps
    assert len(steps) == 2, steps
    failed, recovered = steps
    assert failed.terminal is not None
    assert failed.terminal.kind is StepTerminalKind.FAILED
    assert failed.terminal.error is not None
    assert failed.terminal.error.category is ErrorCategory.SANDBOX_FAILED
    decision_operations = tuple(
        operation
        for operation in snapshot.operations.submitted_by_step(failed.step_id)
        if operation.request.name == MODEL_INFER_SYSCALL
    )
    assert decision_operations == ()
    assert recovered.terminal is not None
    assert recovered.terminal.kind is StepTerminalKind.COMPLETED
    assert snapshot.runs[-1].phase is RunPhase.SUCCEEDED


pytestmark = pytest.mark.contract_family("runtime.execution")
