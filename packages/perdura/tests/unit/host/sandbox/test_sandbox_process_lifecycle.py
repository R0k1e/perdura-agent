from __future__ import annotations

import asyncio
import gc
import json
import os
import signal
import sys
import sysconfig
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.native_shell_launch import native_shell_launch
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.sandbox import SandboxPeerCapability
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderStop,
    bind_provider_stop,
)
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    context_runtime_root,
    sandbox_boot_path,
)
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.runtime.execution.python_runtime_source import (
    capture_python_runtime_source,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import SandboxContinueOutcome
from perdura.infra.runtime.sandbox import isolated_bootstrap
from perdura.infra.runtime.sandbox import process as sandbox_process
from perdura.infra.runtime.sandbox.process import (
    SandboxLaunchConfig,
    SandboxProcess,
    SandboxProcessLifecycle,
    SandboxProcessState,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_host_execution_policy,
)
from perdura.kernel.config import SecurityConfig
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import StepOutput
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
    SandboxExecDeadlineExceeded,
)
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
)
from transitions import MachineError

# Identities of the Step whose logging context happened to be current when the
# sandbox was started. The exit watcher outlives it and must never claim it.
_STEP_ZERO_CONTEXT_ID = "context-lifecycle"
_STEP_ZERO_STEP_ID = "step-zero-that-started-the-sandbox"

# A Step dispatched to an exited sandbox is refused before this deadline
# could matter: the hub below rejects attempted I/O.
_UNREACHED_OPERATION_BUDGET_S = 300.0

_EXIT_RECORD_PREFIX = "[sandbox] subprocess exited"
_CONTEXT_ID = ContextId("sandbox-lifecycle-context")
_RUN_ID = RunId("sandbox-lifecycle-run")


def _runtime_artifacts_root(instance_root: Path) -> Path:
    return context_runtime_artifacts_root(instance_root, _CONTEXT_ID)


class _LifecycleHub:
    def __init__(
        self,
        *,
        connected: bool = False,
        ready: bool = True,
        ready_payload: dict[str, object] | None = None,
    ) -> None:
        self.cmd_addr = "ipc:///tmp/perdura-lifecycle-cmd.sock"
        self.evt_addr = "ipc:///tmp/perdura-lifecycle-evt.sock"
        self._connected = connected
        self._ready = ready
        self._ready_payload = ready_payload or {"type": "sandbox_ready"}
        self.registered = anyio.Event()
        self.released = anyio.Event()
        self.exit_observed = anyio.Event()
        self.handlers: dict[str, Callable[[dict[str, object]], None]] = {}
        self._never_connected = anyio.Event()

    async def ensure_started(self) -> None:
        return None

    def register(
        self,
        task_id: str,
        handler: Callable[[dict[str, object]], None],
    ) -> SandboxPeerCapability:
        self.handlers[task_id] = handler
        self.registered.set()
        return SandboxPeerCapability(token="a" * 43)

    def unregister(self, task_id: str) -> None:
        self.handlers.pop(task_id, None)
        self.released.set()

    async def await_connected(self, task_id: str, timeout: float) -> dict[str, object]:
        del task_id, timeout
        if self._connected:
            return {"type": "zmq_connected"}
        await self._never_connected.wait()
        raise RuntimeError("unreachable CONNECTED wait")

    async def await_ready(self, task_id: str, timeout: float) -> dict[str, object]:
        del task_id, timeout
        if self._connected and self._ready:
            return self._ready_payload
        await self._never_connected.wait()
        raise RuntimeError("unreachable READY wait")

    async def send_to(
        self,
        task_id: str,
        msg: dict[str, object],
        *,
        deadline: LocalDeadline,
    ) -> None:
        del task_id, msg, deadline


class _HandshakeEnteredHub(_LifecycleHub):
    """Reports the moment a boot is blocked waiting for CONNECTED."""

    def __init__(self) -> None:
        super().__init__()
        self.handshake_entered = anyio.Event()

    async def await_connected(self, task_id: str, timeout: float) -> dict[str, object]:
        self.handshake_entered.set()
        return await super().await_connected(task_id, timeout)


def _managed_boundary() -> ResolvedProcessBoundary:
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
        ),
    )


def _bootstrap_peer(body: str) -> list[str]:
    """Export the real child view and receive its ACK before the fixture protocol."""
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        "import runpy, sys; runpy.run_path(sys.argv[1])['export_initial_view'](); "
        + body,
        isolated_bootstrap.__file__,
    ]


async def _runtime_source():
    return capture_python_runtime_source(
        entry=Path(sys.prefix),
        site_packages=Path(sysconfig.get_path("purelib")),
        seed_identity=("lifecycle-unit", "host-interpreter"),
        host_launcher=Path(sys.executable).resolve(),
        host_support_roots=(Path(sys.base_prefix),),
    )


_EXIT_OBSERVATIONS: dict[int, anyio.Event] = {}


@pytest.fixture(autouse=True)
def _default_command(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(
            return_value=_bootstrap_peer("import time; time.sleep(60)"),
        ),
    )

    def record_exit(message) -> None:
        extra = message.record["extra"]
        pid = extra.get("sandbox_pid")
        if pid in _EXIT_OBSERVATIONS and "returncode" in extra:
            _EXIT_OBSERVATIONS[pid].set()

    sink = logger.add(record_exit, level="INFO")
    try:
        yield
    finally:
        logger.remove(sink)
        _EXIT_OBSERVATIONS.clear()


def _sandbox(
    tmp_path: Path,
    hub: _LifecycleHub,
    registry: ProcessRegistry,
    *,
    # The process silence also bounds the real child's bootstrap view export,
    # a fresh interpreter start that a loaded host can delay well past 50 ms.
    # A test that needs a silence to expire states its own short value.
    silence_timeout: float = 5.0,
    launch_silence_timeout: float | None = None,
) -> SandboxProcess:
    runtime_root = context_runtime_root(tmp_path, _CONTEXT_ID)
    snapshot = real_host_execution_snapshot()
    policy = resolve_host_execution_policy(HostExecutionPolicy(), _managed_boundary())
    process_silence = (
        silence_timeout if launch_silence_timeout is None else launch_silence_timeout
    )
    with native_shell_launch(
        workdir=tmp_path,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        host_environment=snapshot,
        host_execution=policy,
        runtime_ro_paths=(),
        runtime_root=runtime_root,
    ) as prepared:
        launch = SandboxLaunchConfig(
            python_runtime_source=_runtime_source,
            task_dotenv=prepared.task_dotenv,
            sandbox_profile=prepared.plan.profile,
            filesystem_sources=prepared.plan.sources,
            filesystem_bindings=prepared.plan.bindings,
            filesystem_ownership=prepared.plan.ownership,
            handle_classes=HandleClassRegistry(),
            host_environment=snapshot,
            environment_root=tmp_path / "environment",
            runtime_artifacts_root=_runtime_artifacts_root(tmp_path),
            media_inputs_root=tmp_path / "media-inputs",
            workdir=tmp_path,
            private_root=tmp_path / ".perdura",
            security_config=SecurityConfig(
                sandbox_silence_timeout=silence_timeout,
            ),
            runtime_identity="task-lifecycle",
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            zmq_hub=hub,
            silence_timeout=process_silence,
            process_boundary=_managed_boundary(),
            process_registry=registry,
            network_admission=NoTaskNetworkEffects(),
        )
    return SandboxProcess(launch)


def test_sandbox_process_lifecycle_rejects_illegal_connected_transition() -> None:
    lifecycle = SandboxProcessLifecycle()

    with pytest.raises(MachineError):
        lifecycle.receive_connected()

    assert lifecycle.state is SandboxProcessState.NEW


async def test_connected_timeout_closes_all_owned_resources(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = _LifecycleHub()
    registry = process_registry
    sandbox = _sandbox(tmp_path, hub, registry, silence_timeout=2.0)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )

    with pytest.raises(
        SandboxCrashError, match="Sandbox transport connection timed out"
    ) as failure:
        await sandbox.start()

    # Negative contract (EXEC-DEADLINE-RECOVERY-001): a boot-time transport
    # timeout is a real sandbox defect, not the exec-step compute deadline, so
    # it must stay the plain crash type and keep reaching FAIL_TASK as today.
    assert type(failure.value) is SandboxCrashError
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert hub.handlers == {}
    assert hub.released.is_set()
    assert registry.live_count == 0
    boot_state = json.loads(
        sandbox_boot_path(
            _runtime_artifacts_root(tmp_path), "task-lifecycle"
        ).read_text(encoding="utf-8")
    )
    assert boot_state["task_id"] == "task-lifecycle"
    assert boot_state["backend"] == "managed_process"
    assert boot_state["lifecycle_state"] == "closed"
    assert boot_state["spawn_status"] == "spawned"
    assert boot_state["handshake_status"] == "timed_out"
    assert boot_state["cleanup_status"] == "succeeded"
    assert boot_state["boot_error"]["code"] == "sandbox_connection_timed_out"


async def test_ready_timeout_distinguishes_connected_child_from_unready_runtime(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = _LifecycleHub(connected=True, ready=False)
    sandbox = _sandbox(tmp_path, hub, process_registry, silence_timeout=2.0)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )

    with pytest.raises(
        SandboxCrashError, match="runtime readiness timed out"
    ) as failure:
        await sandbox.start()

    assert type(failure.value) is SandboxCrashError

    boot_state = json.loads(
        sandbox_boot_path(
            _runtime_artifacts_root(tmp_path), "task-lifecycle"
        ).read_text(encoding="utf-8")
    )
    assert boot_state["boot_error"]["code"] == "sandbox_ready_timed_out"
    assert (
        "ROUTER CONNECTED was received"
        in boot_state["boot_error"]["observed_condition"]
    )


@pytest.mark.parametrize("managed", [False, True])
async def test_exec_block_deadline_expiry_raises_the_typed_deadline_crash(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    managed: bool,
) -> None:
    """EXEC-DEADLINE-RECOVERY-001: exec_block's own compute-deadline timeout
    raises SandboxExecDeadlineExceeded specifically, not the plain
    SandboxCrashError every other crash cause raises, so
    LiveAgentStepExecution._run can recognise this one cause and treat it as
    Agent-correctable instead of terminal."""
    hub = _LifecycleHub(connected=True, ready=True)
    sandbox = _sandbox(tmp_path, hub, process_registry)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )

    await sandbox.start()
    assert sandbox.lifecycle_state is SandboxProcessState.CONNECTED
    timeout_scope: anyio.CancelScope | None = None
    dispatched = anyio.Event()

    @contextmanager
    def dispatch_deadline(delay: float) -> Iterator[anyio.CancelScope]:
        nonlocal timeout_scope
        with anyio.fail_after(delay) as scope:
            timeout_scope = scope
            yield scope

    async def acknowledge_dispatch(
        task_id: str, message: dict[str, object], *, deadline: LocalDeadline
    ) -> None:
        del task_id, deadline
        assert message["type"] == ("prepare_code_runtime" if managed else "exec")
        assert timeout_scope is not None
        dispatched.set()
        timeout_scope.deadline = anyio.current_time()

    monkeypatch.setattr(hub, "send_to", acknowledge_dispatch)
    monkeypatch.setattr(
        sandbox_process,
        "anyio",
        SimpleNamespace(**{**vars(anyio), "fail_after": dispatch_deadline}),
    )
    kill_at = OccurredAt(time.time() + _UNREACHED_OPERATION_BUDGET_S)
    with pytest.raises(SandboxExecDeadlineExceeded) as failure:
        await sandbox.exec_block(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE
                if managed
                else SandboxSubmissionKind.AGENT_STEP,
                token=SubmissionToken("step-exec-deadline"),
                ordinal=0,
            ),
            canonical_code="result = 1",
            code_preparation=CodeRuntimePreparation(args=encoded_python_value({}))
            if managed
            else None,
            first_operation_ordinal=0,
            deadline_at=kill_at,
            kill_at=kill_at,
        )

    assert dispatched.is_set()
    assert failure.value.text_output == ""

    await sandbox.aclose()


async def test_child_exit_before_connected_fails_immediately_and_closes(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = _LifecycleHub()
    registry = process_registry
    sandbox = _sandbox(tmp_path, hub, registry, silence_timeout=2.0)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(
            return_value=_bootstrap_peer(
                "import sys; sys.stderr.write('bootstrap exploded\\n'); raise SystemExit(7)"
            )
        ),
    )

    with pytest.raises(SandboxCrashError, match="rc=7") as failure:
        await sandbox.start()

    assert "bootstrap exploded" in str(failure.value)
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert hub.handlers == {}
    assert registry.live_count == 0


async def test_cancellation_while_awaiting_connected_closes_resources(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = _LifecycleHub()
    registry = process_registry
    sandbox = _sandbox(tmp_path, hub, registry, silence_timeout=30.0)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )
    start_task = asyncio.create_task(sandbox.start())
    await hub.registered.wait()

    start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task

    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert hub.handlers == {}
    assert registry.live_count == 0


@pytest.mark.parametrize("request_kind", ("exec", "control"))
@pytest.mark.parametrize(
    "race",
    (
        "send_failure_then_close",
        "close_then_send_failure",
        "close_then_send_return",
        "cancel_during_send_then_close",
        "close_during_send_then_cancel",
        "cancel_awaiting_result_then_close",
        "close_awaiting_result",
        "result",
    ),
)
async def test_response_future_owner_reaps_every_dispatch_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_registry: ProcessRegistry,
    request_kind: str,
    race: str,
) -> None:
    hub = _LifecycleHub(connected=True)
    sandbox = await _connected_sandbox(tmp_path, hub, process_registry)
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    unhandled: list[dict[str, object]] = []
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    sent = anyio.Event()
    blocked_send = anyio.Event()
    primary = SandboxCrashError("the command transport failed", returncode=73)

    async def send(
        task_id: str, message: dict[str, object], *, deadline: LocalDeadline
    ) -> None:
        if race in {
            "close_then_send_failure",
            "close_then_send_return",
            "close_during_send_then_cancel",
        }:
            await sandbox.aclose()
        sent.set()
        if race in {"send_failure_then_close", "close_then_send_failure"}:
            raise primary
        if race in {"cancel_during_send_then_close", "close_during_send_then_cancel"}:
            await blocked_send.wait()
        if race == "result":
            if request_kind == "exec":
                hub.handlers[task_id](
                    {
                        "type": "exec_result",
                        "seq": message["seq"],
                        "execution_sequence": 1,
                        "exit": "normal",
                        "value": None,
                        "tool_calls": [],
                        "text_output": "",
                    }
                )
            else:
                hub.handlers[task_id](
                    {
                        "type": "check_code_ok",
                        "_seq": message["_seq"],
                        "errors": [],
                        "warnings": [],
                    }
                )

    monkeypatch.setattr(hub, "send_to", send)

    async def invoke():
        if request_kind == "control":
            return await sandbox.check_code("pass")
        return await sandbox.exec_step(
            step_id=StepId("owned-response"),
            step_index=StepSeq(0),
            canonical_code="pass",
            first_operation_ordinal=0,
            deadline_at=OccurredAt(time.time() + _UNREACHED_OPERATION_BUDGET_S),
            kill_at=OccurredAt(time.time() + _UNREACHED_OPERATION_BUDGET_S),
        )

    call = asyncio.create_task(invoke())
    try:
        await sent.wait()
        if "cancel" in race:
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        elif race == "result":
            result = await call
            if request_kind == "exec":
                assert result == SandboxContinueOutcome(
                    output=StepOutput(value=None), text_output=""
                )
            else:
                assert result.errors == () and result.warnings == ()
        else:
            if race == "close_awaiting_result":
                await sandbox.aclose()
            with pytest.raises(SandboxCrashError) as failure:
                await call
            if "send_failure" in race:
                assert failure.value.returncode == primary.returncode
            del failure
        await sandbox.aclose()
        assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
        assert hub.handlers == {}
        assert process_registry.live_count == 0
        with pytest.raises(SandboxCrashError):
            await invoke()
    finally:
        primary.__traceback__ = None
        del call
        await sandbox.aclose()
        await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
        loop.set_exception_handler(previous_handler)
    assert unhandled == [], unhandled


async def _connected_sandbox(
    tmp_path: Path,
    hub: _LifecycleHub,
    registry: ProcessRegistry,
) -> SandboxProcess:
    sandbox = _sandbox(tmp_path, hub, registry)
    # The sandbox is started inside a Step's own logging context, exactly as
    # LiveAgentStepExecution does, so a watcher that inherits it is observable.
    with logger.contextualize(
        context_id=_STEP_ZERO_CONTEXT_ID,
        run_id=str(_RUN_ID),
        step_id=_STEP_ZERO_STEP_ID,
    ):
        await sandbox.start()
    pid = sandbox.pid
    assert pid is not None
    _EXIT_OBSERVATIONS[pid] = hub.exit_observed
    return sandbox


async def _await_exit_observed(hub: _LifecycleHub) -> None:
    """Wait for the public transport release acknowledging the child's exit."""
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await hub.exit_observed.wait()


async def test_settle_scenario_005_unrequested_exit_is_terminal_and_refuses_work(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SETTLE-SCENARIO-005.

    An exit the Host never requested makes the sandbox terminal, and every
    subsequent send is refused immediately rather than awaiting its own
    timeout -- the control command and the Step execution alike.
    """

    hub = _LifecycleHub(connected=True)
    registry = process_registry
    sandbox = await _connected_sandbox(tmp_path, hub, registry)
    assert sandbox.lifecycle_state is SandboxProcessState.CONNECTED

    pid = sandbox.pid
    assert pid is not None
    os.kill(pid, signal.SIGTERM)
    await _await_exit_observed(hub)

    assert sandbox.lifecycle_state is SandboxProcessState.FAILED, (
        "location=test_sandbox_process_lifecycle::SETTLE-SCENARIO-005 "
        "cause=an unrequested SIGTERM exit left the lifecycle accepting work "
        f"context=lifecycle_state={sandbox.lifecycle_state.value!r} "
        "expected=failed"
    )

    async def refuse_transport(
        task_id: str, message: dict[str, object], *, deadline: LocalDeadline
    ) -> None:
        del task_id, message, deadline
        raise AssertionError("An exited sandbox must refuse work before transport I/O")

    monkeypatch.setattr(hub, "send_to", refuse_transport)
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        with pytest.raises(SandboxCrashError) as control_failure:
            await sandbox.load_tools([])
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        with pytest.raises(SandboxCrashError) as step_failure:
            await sandbox.exec_step(
                step_id=StepId("step-after-the-exit"),
                step_index=StepSeq(1),
                canonical_code="pass",
                first_operation_ordinal=0,
                deadline_at=OccurredAt(time.time() + _UNREACHED_OPERATION_BUDGET_S),
                kill_at=OccurredAt(time.time() + _UNREACHED_OPERATION_BUDGET_S),
            )
    assert step_failure.value.returncode == -int(signal.SIGTERM), (
        "location=test_sandbox_process_lifecycle::SETTLE-SCENARIO-005 "
        "cause=the refused Step does not carry the subprocess return code "
        f"context=returncode={step_failure.value.returncode!r} "
        f"expected={-int(signal.SIGTERM)!r} message={control_failure.value!s}"
    )

    await sandbox.aclose()

    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0


async def test_settle_scenario_005_requested_exit_is_not_a_failure(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """SETTLE-SCENARIO-005.

    An exit the Host asked for through ``kill_process`` is expected whatever
    signal delivered it, so it never marks the sandbox failed.
    """

    hub = _LifecycleHub(connected=True)
    registry = process_registry
    sandbox = await _connected_sandbox(tmp_path, hub, registry)

    sandbox.kill_process(reason="test_requested_termination")
    await _await_exit_observed(hub)

    assert sandbox.lifecycle_state is SandboxProcessState.CONNECTED, (
        "location=test_sandbox_process_lifecycle::SETTLE-SCENARIO-005 "
        "cause=an exit the Host requested was classified as a failure "
        f"context=lifecycle_state={sandbox.lifecycle_state.value!r} "
        "expected=connected"
    )

    await sandbox.aclose()

    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED


async def test_settle_scenario_005_exit_record_carries_the_exits_own_context(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """SETTLE-SCENARIO-005.

    The exit watcher outlives the Step that happened to start the sandbox, so
    its records must not report that Step's identity.
    """

    records: list[tuple[str, dict[str, object]]] = []
    sink_id = logger.add(
        lambda message: records.append(
            (str(message.record["message"]), dict(message.record["extra"]))
        ),
        level="INFO",
        format="{message}",
    )
    try:
        hub = _LifecycleHub(connected=True)
        registry = process_registry
        sandbox = await _connected_sandbox(tmp_path, hub, registry)
        pid = sandbox.pid
        assert pid is not None
        os.kill(pid, signal.SIGTERM)
        await _await_exit_observed(hub)
        await sandbox.aclose()
    finally:
        logger.remove(sink_id)

    exit_records = [
        (message, extra)
        for message, extra in records
        if message.startswith(_EXIT_RECORD_PREFIX)
    ]
    assert exit_records, (
        "location=test_sandbox_process_lifecycle::SETTLE-SCENARIO-005 "
        "cause=the exit watcher wrote no record for an unrequested exit "
        f"context=records={[message for message, _ in records]!r} "
        f"expected_prefix={_EXIT_RECORD_PREFIX!r}"
    )
    claimed_step_zero = [
        message
        for message, extra in exit_records
        if extra.get("step_id") == _STEP_ZERO_STEP_ID
    ]
    assert claimed_step_zero == [], (
        "location=test_sandbox_process_lifecycle::SETTLE-SCENARIO-005 "
        "cause=a sandbox exit record claims the step_id captured when the "
        "watcher task was created rather than the exit's own context "
        f"context=records={claimed_step_zero!r} "
        f"captured_step_id={_STEP_ZERO_STEP_ID!r}"
    )


def test_sandbox_lifecycle_failure_is_idempotent_and_still_closes() -> None:
    """SETTLE-SCENARIO-005.

    Repeated observation of one exit transitions once, and a failed sandbox
    still closes through the existing close path.
    """

    lifecycle = SandboxProcessLifecycle()
    lifecycle.register_hub()
    lifecycle.spawn_child()
    lifecycle.await_connected()
    lifecycle.receive_connected()

    lifecycle.fail()
    lifecycle.fail()

    assert lifecycle.state is SandboxProcessState.FAILED

    lifecycle.close()
    lifecycle.cleanup_complete()

    assert lifecycle.state is SandboxProcessState.CLOSED


async def test_connected_then_close_uses_same_lifecycle_owner(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub = _LifecycleHub(connected=True)
    registry = process_registry
    sandbox = _sandbox(tmp_path, hub, registry)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )

    await sandbox.start()

    assert sandbox.lifecycle_state is SandboxProcessState.CONNECTED
    assert registry.live_count == 1

    await sandbox.aclose()

    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert hub.handlers == {}
    assert registry.live_count == 0


async def test_ready_payload_landlock_not_applicable_is_carried_into_boot_state(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sandbox that never attempts Landlock reports not_applicable."""

    hub = _LifecycleHub(
        connected=True,
        ready=True,
        ready_payload={"type": "sandbox_ready", "landlock_outcome": "not_applicable"},
    )
    sandbox = _sandbox(tmp_path, hub, process_registry)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )

    await sandbox.start()

    boot_state = json.loads(
        sandbox_boot_path(
            _runtime_artifacts_root(tmp_path), "task-lifecycle"
        ).read_text(encoding="utf-8")
    )
    assert boot_state["landlock_outcome"] == "not_applicable"

    await sandbox.aclose()


async def test_ready_payload_landlock_outcome_is_carried_into_boot_state(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A historical applied/failed value still decodes; it is not inferred."""

    hub = _LifecycleHub(
        connected=True,
        ready=True,
        ready_payload={"type": "sandbox_ready", "landlock_outcome": "failed"},
    )
    sandbox = _sandbox(tmp_path, hub, process_registry)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )

    await sandbox.start()

    boot_state = json.loads(
        sandbox_boot_path(
            _runtime_artifacts_root(tmp_path), "task-lifecycle"
        ).read_text(encoding="utf-8")
    )
    assert boot_state["landlock_outcome"] == "failed"

    await sandbox.aclose()


async def test_ready_payload_with_no_landlock_outcome_stays_unknown(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older sandbox build that predates this field reports UNKNOWN, never
    a silently assumed APPLIED or FAILED."""

    hub = _LifecycleHub(connected=True, ready=True)
    sandbox = _sandbox(tmp_path, hub, process_registry)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )

    await sandbox.start()

    boot_state = json.loads(
        sandbox_boot_path(
            _runtime_artifacts_root(tmp_path), "task-lifecycle"
        ).read_text(encoding="utf-8")
    )
    assert boot_state["landlock_outcome"] == "unknown"

    await sandbox.aclose()


def _read_boot_state(tmp_path: Path) -> dict[str, Any]:
    return json.loads(
        sandbox_boot_path(
            _runtime_artifacts_root(tmp_path), "task-lifecycle"
        ).read_text(encoding="utf-8")
    )


async def test_host_stop_after_an_await_is_refused_before_submission(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop marked when the pre-spawn await returns is not submitted.

    Nothing suspends between that return and the broker call, so the watcher
    cannot be what keeps the child out of the registry.
    """

    hub = _LifecycleHub()
    registry = process_registry
    sandbox = _sandbox(tmp_path, hub, registry)
    stop = ProviderStop()
    submitted: list[bool] = []
    original_spawn = ManagedProcess.spawn_bootstrap

    async def record_submission(
        cls: type[ManagedProcess],
        argv: list[str] | tuple[str, ...],
        **kwargs: object,
    ) -> ManagedProcess:
        del cls
        submitted.append(True)
        return await original_spawn(argv, **kwargs)

    monkeypatch.setattr(
        ManagedProcess, "spawn_bootstrap", classmethod(record_submission)
    )

    async def build_command(**kwargs: object) -> list[str]:
        stop.set()
        return _bootstrap_peer("import time; time.sleep(60)")

    monkeypatch.setattr(sandbox_process, "build_subprocess_cmd", build_command)
    try:
        with bind_provider_stop(stop):
            with pytest.raises(
                SandboxCrashError, match="host stop is already marked"
            ) as failure:
                await sandbox.start()
    finally:
        await sandbox.aclose()

    assert type(failure.value) is SandboxCrashError
    assert submitted == [], (
        "location=test_sandbox_process_lifecycle."
        "test_host_stop_after_an_await_is_refused_before_submission "
        "cause=a child was submitted after the host stop was marked "
        f"context=submissions={len(submitted)}"
    )
    assert registry.live_count == 0
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert hub.handlers == {}
    boot_state = _read_boot_state(tmp_path)
    assert boot_state["spawn_status"] == "not_started"
    assert boot_state["boot_error"]["code"] == "sandbox_boot_cancelled"
    assert boot_state["boot_error"]["observed_condition"] == (
        "shared host stop marked before the sandbox child was submitted"
    )


async def test_host_stop_marked_as_ready_completes_cancels_the_boot(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """READY returning in the same turn as the mark does not keep the child.

    The mark is applied after the ready await has a payload and before
    completion is claimed. The watcher is still blocked on the stop event,
    so its flag cannot be what decides the boot.
    """

    hub = _LifecycleHub(connected=True, ready=True)
    registry = process_registry
    sandbox = _sandbox(tmp_path, hub, registry)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )
    stop = ProviderStop()
    original_ready = hub.await_ready

    async def ready_then_mark(task_id: str, timeout: float) -> dict[str, object]:
        payload = await original_ready(task_id, timeout)
        stop.set()
        return payload

    monkeypatch.setattr(hub, "await_ready", ready_then_mark)
    try:
        with bind_provider_stop(stop):
            with pytest.raises(
                SandboxCrashError, match="host stop is already marked"
            ) as failure:
                await sandbox.start()
    finally:
        await sandbox.aclose()

    assert type(failure.value) is SandboxCrashError
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0
    assert hub.handlers == {}
    boot_state = _read_boot_state(tmp_path)
    assert boot_state["spawn_status"] == "spawned"
    assert boot_state["handshake_status"] == "cancelled"
    assert boot_state["boot_error"]["code"] == "sandbox_boot_cancelled"
    assert boot_state["cleanup_status"] == "succeeded"


async def test_zero_silence_unfinished_boot_ends_when_the_host_stop_is_marked(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silence zero disables the handshake deadline, not the host-stop watch.

    The stop is marked only after the child is already waiting for CONNECTED.
    A watch that sampled the mark once at entry would leave that child up.
    """

    hub = _HandshakeEnteredHub()
    registry = process_registry
    # SecurityConfig rejects a non-positive silence. The process field is what
    # disables the handshake deadline; zero there must still watch the stop.
    sandbox = _sandbox(tmp_path, hub, registry, launch_silence_timeout=0)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )
    stop = ProviderStop()
    start_task: asyncio.Task[None] | None = None
    try:
        with bind_provider_stop(stop):
            start_task = asyncio.create_task(sandbox.start())
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await hub.handshake_entered.wait()
                assert registry.live_count == 1
                stop.set()
                with pytest.raises(
                    SandboxCrashError, match="host stop is already marked"
                ) as failure:
                    await start_task
        assert type(failure.value) is SandboxCrashError
    finally:
        if start_task is not None and not start_task.done():
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
        await sandbox.aclose()

    assert registry.live_count == 0
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert hub.handlers == {}
    boot_state = _read_boot_state(tmp_path)
    assert boot_state["connection_deadline_seconds"] == 0
    assert boot_state["spawn_status"] == "spawned"
    assert boot_state["boot_error"]["code"] == "sandbox_boot_cancelled"
    assert boot_state["cleanup_status"] == "succeeded"
