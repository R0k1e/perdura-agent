from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import sysconfig
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import anyio
import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.native_shell_launch import native_shell_launch
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_channel import SandboxMessage, StandInChannel
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from loguru import logger
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import HostExecutionPolicy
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
from perdura.infra.process.process_liveness import ProcessIdentity
from perdura.infra.runtime.execution.python_runtime_source import (
    capture_python_runtime_source,
)
from perdura.infra.runtime.sandbox import isolated_bootstrap
from perdura.infra.runtime.sandbox import process as sandbox_process
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CODE_RUN_CANCEL,
    CODE_RUN_RESULT,
    CODE_RUN_START,
    CodeRunExit,
)
from perdura.infra.runtime.sandbox.process import (
    SandboxLaunchConfig,
    SandboxProcess,
    SandboxProcessLifecycle,
    SandboxProcessState,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_host_execution_policy,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.config import SecurityConfig
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
)
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
)
from perdura.primitive.identities import (
    ContextId,
    RunId,
)
from transitions import MachineError

# Identities of the Step whose logging context happened to be current when the
# sandbox was started. The exit watcher outlives it and must never claim it.
_STEP_ZERO_CONTEXT_ID = "context-lifecycle"
_STEP_ZERO_STEP_ID = "step-zero-that-started-the-sandbox"

# A Step dispatched to an exited sandbox is refused before this deadline
# could matter: the channel below never answers.

_EXIT_RECORD_PREFIX = "[sandbox] subprocess exited"
_CONTEXT_ID = ContextId("sandbox-lifecycle-context")
_RUN_ID = RunId("sandbox-lifecycle-run")


def _runtime_artifacts_root(instance_root: Path) -> Path:
    return context_runtime_artifacts_root(instance_root, _CONTEXT_ID)


class _LifecycleChannel(StandInChannel):
    """A child that never reports itself unless the test says it did."""

    def __init__(
        self,
        *,
        connected: bool = False,
        ready: bool = True,
        ready_payload: dict[str, object] | None = None,
        responder: Callable[[SandboxMessage], SandboxMessage | None] | None = None,
    ) -> None:
        super().__init__(
            connected=connected,
            ready=ready,
            ready_payload=ready_payload,
            responder=responder,
        )
        self.exit_observed = anyio.Event()


def _managed_boundary() -> ResolvedProcessBoundary:
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.HANDSHAKE_TIMEOUT,
        ),
    )


def _bootstrap_peer(body: str) -> list[str]:
    """Export the real child view and receive its ACK before the fixture protocol."""
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        "import runpy, sys; runpy.run_path(sys.argv[1])['export_initial_view'](int(sys.argv.pop())); "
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
    channel: _LifecycleChannel,
    registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    *,
    # The process silence also bounds the real child's bootstrap view export,
    # a fresh interpreter start that a loaded host can delay well past 50 ms.
    # A test that needs a silence to expire states its own short value.
    silence_timeout: float = 5.0,
    launch_silence_timeout: float | None = None,
) -> SandboxProcess:
    channel.install(monkeypatch)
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
    channel = _LifecycleChannel()
    registry = process_registry
    sandbox = _sandbox(tmp_path, channel, registry, monkeypatch, silence_timeout=2.0)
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
    assert not channel.is_open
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
    channel = _LifecycleChannel(connected=True, ready=False)
    sandbox = _sandbox(
        tmp_path, channel, process_registry, monkeypatch, silence_timeout=2.0
    )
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
        "the sandbox connected but sandbox_ready was not"
        in boot_state["boot_error"]["observed_condition"]
    )


async def test_child_exit_before_connected_fails_immediately_and_closes(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _LifecycleChannel()
    registry = process_registry
    sandbox = _sandbox(tmp_path, channel, registry, monkeypatch, silence_timeout=2.0)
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
    assert not channel.is_open
    assert registry.live_count == 0


async def test_cancellation_while_awaiting_connected_closes_resources(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _LifecycleChannel()
    registry = process_registry
    sandbox = _sandbox(tmp_path, channel, registry, monkeypatch, silence_timeout=30.0)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )
    start_task = asyncio.create_task(sandbox.start())
    await channel.opened.wait()

    start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task

    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert not channel.is_open
    assert registry.live_count == 0


async def _connected_sandbox(
    tmp_path: Path,
    channel: _LifecycleChannel,
    registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> SandboxProcess:
    sandbox = _sandbox(tmp_path, channel, registry, monkeypatch)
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
    _EXIT_OBSERVATIONS[pid] = channel.exit_observed
    return sandbox


async def _await_exit_observed(channel: _LifecycleChannel) -> None:
    """Wait for the public transport release acknowledging the child's exit."""
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await channel.exit_observed.wait()


async def test_settle_scenario_005_requested_exit_is_not_a_failure(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SETTLE-SCENARIO-005.

    An exit the Host asked for through ``kill_process`` is expected whatever
    signal delivered it, so it never marks the sandbox failed.
    """

    channel = _LifecycleChannel(connected=True)
    registry = process_registry
    sandbox = await _connected_sandbox(tmp_path, channel, registry, monkeypatch)

    assert sandbox.accepts_code
    sandbox.kill_process(reason="test_requested_termination")
    assert not sandbox.accepts_code
    await _await_exit_observed(channel)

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
    monkeypatch: pytest.MonkeyPatch,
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
        channel = _LifecycleChannel(connected=True)
        registry = process_registry
        sandbox = await _connected_sandbox(tmp_path, channel, registry, monkeypatch)
        pid = sandbox.pid
        assert pid is not None
        os.kill(pid, signal.SIGTERM)
        await _await_exit_observed(channel)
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
    lifecycle.prepare()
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
    channel = _LifecycleChannel(connected=True)
    registry = process_registry
    sandbox = _sandbox(tmp_path, channel, registry, monkeypatch)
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
    assert not channel.is_open
    assert registry.live_count == 0


async def test_ready_payload_landlock_not_applicable_is_carried_into_boot_state(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sandbox that never attempts Landlock reports not_applicable."""

    channel = _LifecycleChannel(
        connected=True,
        ready=True,
        ready_payload={"type": "sandbox_ready", "landlock_outcome": "not_applicable"},
    )
    sandbox = _sandbox(tmp_path, channel, process_registry, monkeypatch)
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

    channel = _LifecycleChannel(
        connected=True,
        ready=True,
        ready_payload={"type": "sandbox_ready", "landlock_outcome": "failed"},
    )
    sandbox = _sandbox(tmp_path, channel, process_registry, monkeypatch)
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

    channel = _LifecycleChannel(connected=True, ready=True)
    sandbox = _sandbox(tmp_path, channel, process_registry, monkeypatch)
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

    channel = _LifecycleChannel()
    registry = process_registry
    sandbox = _sandbox(tmp_path, channel, registry, monkeypatch)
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
    assert not channel.is_open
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

    channel = _LifecycleChannel(connected=True, ready=True)
    registry = process_registry
    sandbox = _sandbox(tmp_path, channel, registry, monkeypatch)
    monkeypatch.setattr(
        sandbox_process,
        "build_subprocess_cmd",
        AsyncMock(return_value=_bootstrap_peer("import time; time.sleep(60)")),
    )
    stop = ProviderStop()
    channel.on_ready_read = stop.set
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
    assert not channel.is_open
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

    channel = _LifecycleChannel()
    registry = process_registry
    # SecurityConfig rejects a non-positive silence. The process field is what
    # disables the handshake deadline; zero there must still watch the stop.
    sandbox = _sandbox(
        tmp_path, channel, registry, monkeypatch, launch_silence_timeout=0
    )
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
                await channel.opened.wait()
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
    assert not channel.is_open
    boot_state = _read_boot_state(tmp_path)
    assert boot_state["connection_deadline_seconds"] == 0
    assert boot_state["spawn_status"] == "spawned"
    assert boot_state["boot_error"]["code"] == "sandbox_boot_cancelled"
    assert boot_state["cleanup_status"] == "succeeded"


def _ends_when_cancelled(msg: SandboxMessage) -> SandboxMessage | None:
    if msg["type"] != CODE_RUN_CANCEL:
        return None
    return {
        "type": CODE_RUN_RESULT,
        "execution_sequence": 1,
        "submission_token": msg["submission_token"],
        "exit": "cancelled",
    }


async def test_a_cancel_follows_the_start_of_code_that_is_being_sent(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start waits for a stopped process, which the cancel finds running."""

    channel = _LifecycleChannel(connected=True, responder=_ends_when_cancelled)
    sandbox = _sandbox(
        tmp_path,
        channel,
        process_registry,
        monkeypatch,
        silence_timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    ended: list[CodeRunExit] = []
    answered: list[bool] = []
    stopped = True

    def is_stopped(_identity: ProcessIdentity) -> bool:
        return stopped and anyio.get_current_task().name == "start"

    async def run() -> None:
        result = await sandbox.run_code(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("cancelled"),
                ordinal=0,
            ),
            canonical_code="pass",
            code_preparation=CodeRuntimePreparation(args=encoded_python_value({})),
            context=CodeRunContextBinding(
                context_id=_CONTEXT_ID,
                instructions="",
                workspace=tmp_path,
                agentdir=tmp_path,
                userdir=tmp_path,
                dashboard_channel_id=operator_channel_id(_CONTEXT_ID),
            ),
        )
        ended.append(result.exit)

    async def cancel() -> None:
        answered.append(await sandbox.cancel_code("cancelled"))

    await sandbox.start()
    try:
        assert not await sandbox.cancel_code("cancelled")
        monkeypatch.setattr(sandbox_process, "process_identity_is_stopped", is_stopped)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(run, name="start")
                await anyio.wait_all_tasks_blocked()
                tasks.start_soon(cancel)
                await anyio.wait_all_tasks_blocked()
                assert channel.sent == []
                stopped = False
        # Ended code was sent, so a late cancel does not call it unsent.
        assert await sandbox.cancel_code("cancelled")
    finally:
        await sandbox.aclose()

    assert [msg["type"] for msg in channel.sent] == [CODE_RUN_START, CODE_RUN_CANCEL]
    assert ended == [CodeRunExit.CANCELLED]
    assert answered == [True]
