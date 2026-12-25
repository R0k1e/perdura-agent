"""Recovered behavior: sandbox attach and orderly process cleanup.

The tests observe only public results: shared-blob ownership attribution, the
restart outcome reconciliation, and what a terminating sandbox subprocess
reports.
"""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_channel import StandInChannel, sent_message
from helpers.sandbox_process_launch import (
    bootstrap_peer,
    compile_sandbox_process_launch,
)
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from loguru import logger
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import (
    SandboxProcessHome,
    SandboxProfile,
)
from perdura.abi.execution.syscall import (
    OperationOutcomeUnknown,
)
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.infra.runtime.sandbox.held_filesystem_view import HeldDirectoryAnchor
from perdura.infra.runtime.sandbox.patches import resolve_compute_ceilings
from perdura.infra.runtime.sandbox.process import (
    SandboxLaunchConfig,
    SandboxProcess,
    SandboxProcessState,
)
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeRegistry,
    TaskProcessHomeNamespace,
    UnreleasedProcessHome,
)
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential
from perdura.kernel.config import SecurityConfig
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.plugins.builtin.shell.driver import ShellInvocationHandle
from perdura.primitive.identities import (
    ContextId,
    RunId,
    StepId,
)

_CONTEXT_ID = ContextId("context-sandbox-process")
_RUN_ID = RunId("run-sandbox-process")
_RUNTIME_IDENTITY = "sandbox-process-cleanup"
_IDLE_CHILD = "import signal; signal.pause()"


class _TerminationLog:
    """Loguru sink recording sandbox termination reports."""

    def __init__(self, marker: str) -> None:
        self.records: list[tuple[str, str]] = []
        self.matched = asyncio.Event()
        self._marker = marker

    def __call__(self, message: object) -> None:
        record = getattr(message, "record", None)
        if not isinstance(record, dict):
            return
        entry = (str(record["level"].name), str(record["message"]))
        self.records.append(entry)
        if self._marker in entry[1]:
            self.matched.set()

    def matching(self, level: str, fragment: str) -> list[str]:
        return [
            text
            for record_level, text in self.records
            if record_level == level and fragment in text
        ]


class _TestSandboxProcess(SandboxProcess):
    async def _build_subprocess_cmd(self) -> list[str]:
        return bootstrap_peer(_IDLE_CHILD)


@contextmanager
def _termination_log(marker: str) -> Iterator[_TerminationLog]:
    watch = _TerminationLog(marker)
    sink_id = logger.add(watch, level="TRACE")
    try:
        yield watch
    finally:
        logger.remove(sink_id)


async def _sandbox(
    workdir: Path,
    registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    *,
    process_home: SandboxProcessHome | None = None,
    home_registry: ProcessHomeRegistry | None = None,
) -> SandboxProcess:
    StandInChannel().install(monkeypatch)
    workdir.mkdir(parents=True, exist_ok=True)
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.HANDSHAKE_TIMEOUT,
        ),
    )
    prepared = await compile_sandbox_process_launch(
        process_registry=registry,
        workdir=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        boundary=boundary,
        runtime_root=workdir / "runtime",
        environment_root=workdir / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        private_root=workdir / ".perdura",
    )
    return _TestSandboxProcess(
        SandboxLaunchConfig(
            task_dotenv=prepared.task_dotenv,
            python_runtime_source=prepared.python_runtime_source,
            filesystem_sources=prepared.plan.sources,
            filesystem_bindings=prepared.plan.bindings,
            filesystem_ownership=prepared.plan.ownership,
            network_admission=NoTaskNetworkEffects(),
            handle_classes=HandleClassRegistry(),
            host_environment=prepared.host_environment,
            environment_root=workdir / "environment",
            runtime_artifacts_root=workdir / "runtime",
            media_inputs_root=(workdir / "runtime") / "media-inputs",
            workdir=workdir,
            private_root=workdir / ".perdura",
            security_config=SecurityConfig(
                sandbox_silence_timeout=30.0,
            ),
            runtime_identity=_RUNTIME_IDENTITY,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            silence_timeout=30.0,
            sandbox_profile=prepared.plan.profile.model_copy(
                update={"process_home": process_home}
            ),
            process_boundary=ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.MANAGED_PROCESS,
                guarantees=(
                    ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
                    ProcessBoundaryGuarantee.HANDSHAKE_TIMEOUT,
                ),
            ),
            process_registry=registry,
            process_home_registry=home_registry,
        )
    )


def _sandbox_home(
    root: Path,
    registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[SandboxProcessHome, ProcessHomeRegistry]:
    root.mkdir()
    for name in ("lower", "upper", "work", "merged"):
        (root / name).mkdir()
    home = SandboxProcessHome(
        host_home=str(root / "lower"),
        lower=str(root / "lower"),
        upper=str(root / "upper"),
        work=str(root / "work"),
        merged=str(root / "merged"),
    )

    async def create(
        *,
        runtime_identity: str,
        process_home: SandboxProcessHome,
        credential_files: tuple[Path, ...],
    ) -> TaskProcessHomeNamespace:
        del credential_files
        descriptor = os.open(process_home.merged, os.O_RDONLY | os.O_DIRECTORY)
        try:
            anchor = HeldDirectoryAnchor(descriptor)
        finally:
            os.close(descriptor)
        return TaskProcessHomeNamespace(
            merged_anchor=anchor,
            runtime_identity=runtime_identity,
            process_home=process_home,
            user_namespace_fd=os.open(os.devnull, os.O_RDONLY),
            mount_namespace_fd=os.open(os.devnull, os.O_RDONLY),
        )

    def wrap(
        self: TaskProcessHomeNamespace,
        argv: tuple[str, ...] | list[str],
        *,
        credential: NamespaceCredential = NamespaceCredential.ORDINARY,
    ) -> tuple[str, ...]:
        return tuple(argv)

    monkeypatch.setattr(TaskProcessHomeNamespace, "wrap", wrap)
    return home, ProcessHomeRegistry(registry, namespace_factory=create)


async def test_unconfirmed_child_exit_retains_the_process_home(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, homes = _sandbox_home(tmp_path / "home", process_registry, monkeypatch)
    workdir = tmp_path / "workdir"
    sandbox = await _sandbox(
        workdir, process_registry, monkeypatch, process_home=home, home_registry=homes
    )
    managed: ManagedProcess | None = None
    real_hard_kill = ManagedProcess.hard_kill

    async def unconfirmed_kill(
        self: ManagedProcess, *, wait_timeout: float = 5.0
    ) -> int | None:
        nonlocal managed
        managed = self
        return None

    try:
        await sandbox.start()
        monkeypatch.setattr(ManagedProcess, "hard_kill", unconfirmed_kill)

        await sandbox.aclose()
        await sandbox.aclose()

        assert managed is not None and managed.is_alive
        assert sandbox.lifecycle_state is SandboxProcessState.FAILED
        assert homes.unreleased_namespaces() == (
            UnreleasedProcessHome(
                runtime_identity=_RUNTIME_IDENTITY, process_home=home
            ),
        )
    finally:
        monkeypatch.setattr(ManagedProcess, "hard_kill", real_hard_kill)
        if managed is not None:
            await real_hard_kill(managed)
        await homes.aclose()
        await sandbox.aclose()


async def test_failed_home_release_remains_a_failed_sandbox_close(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, homes = _sandbox_home(tmp_path / "home", process_registry, monkeypatch)
    occupied = Path(home.merged) / "still-mounted"
    workdir = tmp_path / "workdir"
    sandbox = await _sandbox(
        workdir, process_registry, monkeypatch, process_home=home, home_registry=homes
    )
    try:
        await sandbox.start()
        occupied.write_text("occupied", encoding="utf-8")
        with pytest.raises(OSError):
            await sandbox.aclose()
        await sandbox.aclose()

        assert sandbox.lifecycle_state is SandboxProcessState.FAILED
        assert homes.unreleased_namespaces() == (
            UnreleasedProcessHome(
                runtime_identity=_RUNTIME_IDENTITY, process_home=home
            ),
        )
    finally:
        occupied.unlink(missing_ok=True)
        await sandbox.aclose()


class _OutcomeUnknownChannel:
    """Host end that reports an unrecoverable restart outcome."""

    def __init__(self, context: SandboxProcessContext) -> None:
        self.context = context
        self.requests: list[dict[str, Any]] = []

    def put(self, parts: list[bytes | memoryview]) -> None:
        message = sent_message(parts)
        if message.get("type") != "syscall_request":
            return
        self.requests.append(message)
        pending = self.context.pending_syscalls.get(str(message["operation_id"]))
        if pending is None or pending.done():
            return
        pending.set_result(
            {
                "operation_id": message["operation_id"],
                "outcome": {
                    "kind": "succeeded",
                    "result": {
                        "value": {
                            "kind": "outcome_unknown",
                            "error": {
                                "category": "external",
                                "code": "restart_outcome_unknown",
                                "developer": {
                                    "summary": "Shell invocation outcome is unknown"
                                },
                                "agent_sentence": "The shell invocation's outcome is unknown.",
                                "details": {},
                            },
                        },
                    },
                },
            }
        )


def _outcome_unknown_context(workdir: Path) -> SandboxProcessContext:
    security_config = SecurityConfig()
    context = SandboxProcessContext(
        patch=build_patch_config(
            workdir=workdir,
            private_root=workdir / ".perdura",
            runtime_artifacts_root=workdir / "runtime",
            environment_root=workdir / "runtime" / "environment",
            media_inputs_root=workdir / "runtime" / "media-inputs",
            security_config=security_config,
            compute_ceilings=resolve_compute_ceilings(
                rlimit_as_mb=security_config.rlimit_as_mb,
                rlimit_cpu_seconds=security_config.rlimit_cpu_seconds,
            ),
            builtin_module_specs=(),
            top_level_tool_specs=(),
            sandbox_ctx_setter_spec=None,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            timezone_name=None,
            tool_docs_snapshot=None,
            sandbox_profile=SandboxProfile(
                profile_id="test-sandbox",
                file_read_roots=(str(workdir.resolve()),),
                file_write_roots=(str(workdir.resolve()),),
            ),
            process_boundary_guarantees=(),
        ),
        workdir=str(workdir),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        runtime_identity=_RUNTIME_IDENTITY,
    )
    context.channel_writer = _OutcomeUnknownChannel(context)
    context.current_step_id = StepId("step-lost-result")
    return context


async def test_restart_outcome_unknown_is_a_typed_terminal_failure(
    tmp_path: Path,
) -> None:
    context = _outcome_unknown_context(tmp_path)
    set_sandbox_ctx(SandboxCtxBus(context))
    set_tool_invoker(invoke_visible_tool_async)
    handle = ShellInvocationHandle(
        operation_id="operation-lost",
        invocation_id="invocation-lost",
        command=("echo", "hello"),
        session_id="session-lost",
    )

    try:
        with pytest.raises(OperationOutcomeUnknown, match="outcome is unknown"):
            await handle
    finally:
        set_sandbox_ctx(None)
        set_tool_invoker(None)


@pytest.mark.parametrize("sig", (signal.SIGTERM, signal.SIGABRT))
async def test_unrequested_sigterm_is_reported_as_an_error(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
    sig: signal.Signals,
) -> None:
    """A signal number is not evidence that the Host expected the exit."""

    sandbox = await _sandbox(tmp_path / "workdir", process_registry, monkeypatch)

    try:
        with _termination_log("subprocess exited unexpectedly") as watch:
            await sandbox.start()
            child_pid = sandbox.pid
            assert child_pid is not None

            os.kill(child_pid, sig)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await watch.matched.wait()

        unexpected = watch.matching("ERROR", "subprocess exited unexpectedly")
        assert len(unexpected) == 1
        # exit_watcher cannot learn who sent the signal, but it must still
        # report the best-effort host context it does have (sibling process
        # bookkeeping, host load/memory where the platform exposes it).
        assert "sibling_live_count=" in unexpected[0]
        assert "host_load1=" in unexpected[0]
        assert "host_mem_available_kb=" in unexpected[0]
        assert watch.matching("INFO", "exited after expected termination") == []
    finally:
        await sandbox.aclose()


async def test_sandbox_has_its_own_process_group_apart_from_the_broker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sandbox subprocess must not share the broker's OS process group.

    A signal aimed at the broker's own process group must not reach the
    sandbox without a recorded execution reason.
    """

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        sandbox = await _sandbox(tmp_path / "workdir", registry, monkeypatch)
        try:
            with _termination_log("subprocess exited unexpectedly") as watch:
                await sandbox.start()
                sandbox_pid = sandbox.pid
                assert sandbox_pid is not None

                assert os.getpgid(sandbox_pid) != os.getpgid(broker.pid)
                os.killpg(os.getpgid(broker.pid), signal.SIGTERM)
                # The sandbox itself stays alive after a broker-group signal.
                os.kill(sandbox_pid, 0)
            assert watch.matching("ERROR", "subprocess exited unexpectedly") == []
        finally:
            await sandbox.aclose()


async def test_broker_loss_settles_running_sandbox_without_hanging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Killing the broker settles its running sandbox instead of leaving a hang."""

    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        sandbox = await _sandbox(tmp_path / "workdir", registry, monkeypatch)
        try:
            with _termination_log("ProcessBrokerLost") as watch:
                await sandbox.start()
                assert broker.pid is not None
                os.kill(broker.pid, signal.SIGKILL)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await watch.matched.wait()
            assert watch.matching("DEBUG", "ProcessBrokerLost")
        finally:
            await sandbox.aclose()


async def test_host_requested_termination_is_not_reported_as_a_crash(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``kill_process`` is the sole authority on whether an exit was expected."""

    sandbox = await _sandbox(tmp_path / "workdir", process_registry, monkeypatch)

    try:
        with _termination_log("exited after expected termination") as watch:
            await sandbox.start()
            assert sandbox.pid is not None

            sandbox.kill_process(reason="test_requested_termination")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await watch.matched.wait()

        assert watch.matching("INFO", "exited after expected termination")
        assert watch.matching("ERROR", "subprocess exited unexpectedly") == []
    finally:
        await sandbox.aclose()


pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.sandbox"),
]
