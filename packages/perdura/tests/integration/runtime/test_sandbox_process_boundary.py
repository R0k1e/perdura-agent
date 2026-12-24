"""Recovered behavior: the sandbox subprocess boundary.

Every test drives the real ``SandboxProcess`` public surface (start, control
commands, syscall dispatch, close) plus the real workdir artifacts it owns. The
ZMQ hub and the launch command are the only stand-ins: they are the true
external edges (transport and OS process image). A test whose contract is a
resource the real sandbox image itself creates keeps both edges real instead.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Never

import anyio
import pytest
from helpers.idle_maintenance import worth_folding
from helpers.native_external_runs import native_external_runs
from helpers.native_run_execution import (
    CallbackCodeRuns,
    build_native_scheduler,
)
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.python_values import encoded_python_value
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_process_launch import (
    bootstrap_peer,
    compile_sandbox_process_launch,
)
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from loguru import logger
from perdura.abi.execution.context_operations import (
    ContextHostOperation,
    ContextSendRequest,
)
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.python_value import PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox import SandboxPeerCapability
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOrigin,
    OperationOutcome,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.plugin.sandbox_bindings import (
    CallableBindingSpec,
)
from perdura.app.code_run_submission import (
    read_model_inference,
    record_inference_end,
    submit_model_code,
)
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.contracts.public.context_creation import ContextCreated
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    context_runtime_root,
    context_store_root,
    core_dump_root,
    sandbox_boot_path,
    sandbox_patch_config_path,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.code_run_sandbox import ResidentCodeRunExecutor
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    RecordedSandboxSyscallDispatcher,
    step_operation_origin,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox import process as sandbox_module
from perdura.infra.runtime.sandbox.blob_store import decode_uid, open_shared_memory
from perdura.infra.runtime.sandbox.code_run_protocol import CodeRunExit
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.infra.runtime.sandbox.process import (
    SandboxControlProtocolError,
    SandboxLaunchConfig,
    SandboxProcess,
    SandboxProcessState,
)
from perdura.infra.runtime.sandbox.python_value import materialize_python_value
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSubmission,
    InferenceExecution,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.inference_prompt import render_inference_prompt
from perdura.kernel.execution.namespace_generation import (
    AvailableNamespaceValueGraph,
    NamespaceGenerationManifest,
    NamespaceGenerationPayload,
    NamespaceGenerationRead,
    NamespacePayloadChecksum,
)
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
)
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_namespace_restore,
)
from perdura.kernel.execution.sandbox_errors import SandboxCrashError
from perdura.kernel.execution.termination import CoreDump, core_dump_path
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_TASK_ID = "task-sandbox-boundary"
_CONTEXT_ID = ContextId("sandbox-boundary-context")
_RUN_ID = RunId("sandbox-boundary-run")
_SANDBOX_STDERR_PREFIX = "[sandbox stderr] "

type BoundaryMessage = dict[str, Any]
type Responder = Callable[[BoundaryMessage], BoundaryMessage | None]


class _BoundaryHub:
    """Stand-in for the ZMQ transport between host and sandbox subprocess."""

    def __init__(
        self,
        *,
        ready: bool = True,
        responder: Responder | None = None,
    ) -> None:
        self.cmd_addr = "ipc:///tmp/perdura-recovered-boundary-cmd.sock"
        self.evt_addr = "ipc:///tmp/perdura-recovered-boundary-evt.sock"
        self.sent: list[BoundaryMessage] = []
        self.handlers: dict[str, Callable[[BoundaryMessage], None]] = {}
        self.sent_event = asyncio.Event()
        self._ready = ready
        self._responder = responder
        self._never_ready = anyio.Event()

    async def ensure_started(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def register(
        self, task_id: str, handler: Callable[[BoundaryMessage], None]
    ) -> SandboxPeerCapability:
        self.handlers[task_id] = handler
        return SandboxPeerCapability(token="a" * 43)

    def unregister(self, task_id: str) -> None:
        self.handlers.pop(task_id, None)

    async def await_connected(self, task_id: str, timeout: float) -> BoundaryMessage:
        del task_id, timeout
        if self._ready:
            return {"type": "zmq_connected"}
        await self._never_ready.wait()
        raise RuntimeError("unreachable CONNECTED wait")

    async def await_ready(self, task_id: str, timeout: float) -> BoundaryMessage:
        del task_id, timeout
        if self._ready:
            return {"type": "sandbox_ready"}
        await self._never_ready.wait()
        raise RuntimeError("unreachable READY wait")

    async def send_to(
        self, task_id: str, msg: BoundaryMessage, *, deadline: LocalDeadline
    ) -> None:
        del deadline
        self.sent.append(msg)
        self.sent_event.set()
        if self._responder is None:
            return
        reply = self._responder(msg)
        handler = self.handlers.get(task_id)
        if reply is None or handler is None:
            return
        handler(reply)

    def messages_of_type(self, message_type: str) -> list[BoundaryMessage]:
        return [msg for msg in self.sent if msg.get("type") == message_type]

    async def wait_for_type(self, message_type: str) -> BoundaryMessage:
        while not self.messages_of_type(message_type):
            self.sent_event.clear()
            await self.sent_event.wait()
        return self.messages_of_type(message_type)[0]


class _LogWatch:
    """Loguru sink that records emitted records and signals a match."""

    def __init__(self, predicate: Callable[[str, str], bool]) -> None:
        self.records: list[tuple[str, str]] = []
        self.matched = asyncio.Event()
        self._predicate = predicate

    def __call__(self, message: object) -> None:
        record = getattr(message, "record", None)
        if not isinstance(record, dict):
            return
        entry = (str(record["level"].name), str(record["message"]))
        self.records.append(entry)
        if self._predicate(*entry):
            self.matched.set()

    def sandbox_stderr_records(self) -> list[tuple[str, str]]:
        records: list[tuple[str, str]] = []
        for level, text in self.records:
            if not text.startswith(_SANDBOX_STDERR_PREFIX):
                continue
            process_context, separator, child_text = text.removeprefix(
                _SANDBOX_STDERR_PREFIX
            ).partition(" ")
            if not process_context.startswith("sandbox_pid=") or separator == "":
                continue
            records.append((level, child_text))
        return records

    def messages_at(self, level: str) -> list[str]:
        return [text for record_level, text in self.records if record_level == level]


@contextmanager
def _log_watch(predicate: Callable[[str, str], bool]) -> Iterator[_LogWatch]:
    watch = _LogWatch(predicate)
    sink_id = logger.add(watch, level="TRACE")
    try:
        yield watch
    finally:
        logger.remove(sink_id)


def _managed_boundary() -> ResolvedProcessBoundary:
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
        ),
    )


async def _sandbox(
    workdir: Path,
    hub: _BoundaryHub,
    registry: ProcessRegistry,
    *,
    monkeypatch: pytest.MonkeyPatch,
    child_program: str,
    silence_timeout: float = 30.0,
    egress_socket_path: Path | None = None,
    exports_view: bool = True,
) -> SandboxProcess:
    workdir.mkdir(parents=True, exist_ok=True)
    runtime_root = context_runtime_root(workdir.parent, _CONTEXT_ID)
    runtime_artifacts_root = context_runtime_artifacts_root(workdir.parent, _CONTEXT_ID)
    boundary = _managed_boundary()
    prepared = await compile_sandbox_process_launch(
        process_registry=registry,
        workdir=workdir,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        boundary=boundary,
        runtime_root=runtime_root,
        environment_root=workdir / "environment",
        media_inputs_root=runtime_artifacts_root / "media-inputs",
        private_root=workdir / ".perdura",
    )
    sandbox = SandboxProcess(
        SandboxLaunchConfig(
            task_dotenv=prepared.task_dotenv,
            python_runtime_source=prepared.python_runtime_source,
            filesystem_sources=prepared.plan.sources,
            filesystem_bindings=prepared.plan.bindings,
            filesystem_ownership=prepared.plan.ownership,
            network_admission=NoTaskNetworkEffects(),
            sandbox_profile=prepared.plan.profile,
            handle_classes=HandleClassRegistry(),
            egress_socket_path=egress_socket_path,
            host_environment=prepared.host_environment,
            environment_root=workdir / "environment",
            runtime_artifacts_root=runtime_artifacts_root,
            media_inputs_root=runtime_artifacts_root / "media-inputs",
            workdir=workdir,
            private_root=workdir / ".perdura",
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            security_config=SecurityConfig(
                sandbox_silence_timeout=silence_timeout,
            ),
            runtime_identity=_TASK_ID,
            zmq_hub=hub,
            silence_timeout=silence_timeout,
            process_boundary=_managed_boundary(),
            process_registry=registry,
        )
    )

    original_build = sandbox_module.build_subprocess_cmd

    async def build(*, workdir: Path, **arguments) -> list[str]:
        if workdir == prepared_workdir:
            if not exports_view:
                # A launcher such as bwrap that fails before the runtime runs.
                return [sys.executable, "-I", "-S", "-c", child_program]
            return bootstrap_peer(child_program)
        return await original_build(workdir=workdir, **arguments)

    prepared_workdir = workdir
    monkeypatch.setattr(sandbox_module, "build_subprocess_cmd", build)
    return sandbox


_IDLE_CHILD = "import signal; signal.pause()"


_STDERR_LEVEL_CHILD = (
    "import signal, sys\n"
    "sys.stderr.write("
    "'2026-05-11 13:11:32.511 | INFO     | __main__:_boot:952 - "
    "[BOOT] patches installed\\n')\n"
    "sys.stderr.write("
    "'2026-05-11 13:11:32.512 | WARNING  | __main__:_boot:952 - "
    "[BOOT] install_patches FAILED\\n')\n"
    "sys.stderr.write('[BOOT] fallback raw line\\n')\n"
    "sys.stderr.flush()\n"
    "signal.pause()\n"
)


_CRASHING_CHILD = (
    "import sys\n"
    "sys.stderr.write('bwrap: No permissions to create new namespace\\n')\n"
    "sys.stderr.write('See https://deb.li/bubblewrap\\n')\n"
    "sys.stderr.flush()\n"
    "raise SystemExit(7)\n"
)


def _patch_config_probe_child(record_path: Path) -> str:
    return (
        "import json, os, pathlib\n"
        "observed_path = os.environ['PERDURA_PATCH_CONFIG_PATH']\n"
        "content = pathlib.Path(observed_path).read_text(encoding='utf-8')\n"
        f"pathlib.Path({str(record_path)!r}).write_text(\n"
        "    json.dumps({'path': observed_path, 'config': json.loads(content)}),\n"
        "    encoding='utf-8',\n"
        ")\n"
        "raise SystemExit(0)\n"
    )


_GEN_CONTEXT_ID = ContextId("sandbox-state-context")
_GEN_RUN_ID = RunId("sandbox-state-run")
_GEN_ANCHOR_MESSAGE_ID = MessageId("message-sandbox-state")
_GEN_ANCHOR_COMMAND_ID = CommandId("command-sandbox-state")


def _manifest(value_graph_payload: bytes) -> NamespaceGenerationManifest:
    return NamespaceGenerationManifest(
        step_terminal_message_id=_GEN_ANCHOR_MESSAGE_ID,
        committed_command_id=_GEN_ANCHOR_COMMAND_ID,
        value_graph=AvailableNamespaceValueGraph(
            payload_size=len(value_graph_payload),
            checksum=NamespacePayloadChecksum(sha256(value_graph_payload).hexdigest()),
            payload=value_graph_payload,
        ),
        handle_bindings=(),
        observation=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(),
            variable_memory_total_bytes=0,
        ),
    )


def _stored_value_graph(generation_read: NamespaceGenerationRead) -> bytes:
    generation = decode_generation(generation_read.payload)
    if not isinstance(generation, NamespaceGenerationPayload):
        raise AssertionError(
            "stored envelope must decode to a generation payload; "
            f"decoded={type(generation).__name__}"
        )
    payload = generation.value_graph
    if payload is None:
        raise AssertionError("stored generation must carry an available value graph")
    return payload


def _syscall_request_message(*, operation_id: str, name: str) -> BoundaryMessage:
    return {
        "type": "syscall_request",
        "operation_id": operation_id,
        "step_id": "step-boundary",
        "execution_sequence": 1,
        "deadline_at": time.time() + 30.0,
        "name": name,
        "tool_name": None,
        "arguments": {},
    }


async def test_sandbox_stderr_levels_stay_observable_after_boot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_STDERR_LEVEL_CHILD,
    )

    def _saw_raw_line(level: str, text: str) -> bool:
        del level
        return text.endswith(" [BOOT] fallback raw line")

    try:
        with _log_watch(_saw_raw_line) as watch:
            await sandbox.start()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await watch.matched.wait()

        exact_prefix = f"{_SANDBOX_STDERR_PREFIX}sandbox_pid={sandbox.pid} "
        assert all(
            text.startswith(exact_prefix)
            for _, text in watch.records
            if text.startswith(_SANDBOX_STDERR_PREFIX)
        )
        assert watch.sandbox_stderr_records() == [
            (
                "DEBUG",
                "2026-05-11 13:11:32.511 | INFO     | __main__:_boot:952 - "
                "[BOOT] patches installed",
            ),
            (
                "WARNING",
                "2026-05-11 13:11:32.512 | WARNING  | __main__:_boot:952 - "
                "[BOOT] install_patches FAILED",
            ),
            ("WARNING", "[BOOT] fallback raw line"),
        ]
    finally:
        await sandbox.aclose()


async def test_buffered_crash_snippet_survives_child_exit_before_handshake(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    workdir = tmp_path / "workdir"
    hub = _BoundaryHub(ready=False)
    registry = process_registry
    sandbox = await _sandbox(
        workdir, hub, registry, monkeypatch=monkeypatch, child_program=_CRASHING_CHILD
    )

    try:
        with pytest.raises(SandboxCrashError) as failure:
            await sandbox.start()
    finally:
        await sandbox.aclose()

    assert "bwrap: No permissions to create new namespace" in str(failure.value)
    assert "See https://deb.li/bubblewrap" in str(failure.value)
    boot_state = json.loads(
        sandbox_boot_path(
            context_runtime_artifacts_root(workdir.parent, _CONTEXT_ID),
            _TASK_ID,
        ).read_text(encoding="utf-8")
    )
    bounded_stderr = boot_state["boot_error"]["bounded_stderr"]
    assert "bwrap: No permissions to create new namespace" in bounded_stderr
    assert "See https://deb.li/bubblewrap" in bounded_stderr


async def test_a_launcher_that_exits_before_the_view_export_reports_its_stderr(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    workdir = tmp_path / "workdir"
    hub = _BoundaryHub(ready=False)
    sandbox = await _sandbox(
        workdir,
        hub,
        process_registry,
        monkeypatch=monkeypatch,
        child_program=_CRASHING_CHILD,
        exports_view=False,
    )

    try:
        with pytest.raises(SandboxCrashError) as failure:
            await sandbox.start()
    finally:
        await sandbox.aclose()

    assert failure.value.returncode == 7
    assert "bwrap: No permissions to create new namespace" in str(failure.value)
    boot_state = json.loads(
        sandbox_boot_path(
            context_runtime_artifacts_root(workdir.parent, _CONTEXT_ID),
            _TASK_ID,
        ).read_text(encoding="utf-8")
    )
    assert boot_state["boot_error"]["child_returncode"] == 7
    bounded_stderr = boot_state["boot_error"]["bounded_stderr"]
    assert "bwrap: No permissions to create new namespace" in bounded_stderr
    assert "See https://deb.li/bubblewrap" in bounded_stderr


async def test_expected_termination_is_orderly_and_keeps_pending_work_alive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    def _saw_expected_exit(level: str, text: str) -> bool:
        del level
        return "subprocess exited after expected termination" in text

    pending: asyncio.Task[object] | None = None
    try:
        with _log_watch(_saw_expected_exit) as watch:
            await sandbox.start()
            pending = asyncio.create_task(sandbox.check_code("value = 1"))
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await hub.wait_for_type("check_code")

            assert sandbox.lifecycle_state is SandboxProcessState.CONNECTED
            sandbox.kill_process(reason="exec_step_cancelled")

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await watch.matched.wait()

        assert pending.done() is False
        assert not [
            text
            for text in watch.messages_at("ERROR")
            if "subprocess exited unexpectedly" in text
        ]
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await sandbox.aclose()


async def test_patch_configuration_exists_only_under_the_run_artifacts_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    workdir = tmp_path / "workdir"
    workdir.mkdir(parents=True)
    record_path = tmp_path / "patch-config-observed.json"
    hub = _BoundaryHub(ready=False)
    registry = process_registry
    sandbox = await _sandbox(
        workdir,
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_patch_config_probe_child(record_path),
    )

    try:
        with pytest.raises(SandboxCrashError):
            await sandbox.start()
    finally:
        await sandbox.aclose()

    observed = json.loads(record_path.read_text(encoding="utf-8"))
    observed_path = Path(observed["path"])
    expected_path = sandbox_patch_config_path(
        context_runtime_artifacts_root(workdir.parent, _CONTEXT_ID),
        _TASK_ID,
    )
    assert observed_path == expected_path
    assert not observed_path.is_relative_to(workdir.resolve())
    assert observed["config"]["type"] == "patch_config"
    assert observed["config"]["workdir"] == str(workdir.resolve())
    assert not (workdir / ".perdura" / "runtime" / "bootstrap").exists()


async def test_patch_configuration_is_cleaned_after_the_sandbox_boots(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    workdir = tmp_path / "workdir"
    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        workdir, hub, registry, monkeypatch=monkeypatch, child_program=_IDLE_CHILD
    )
    patch_config_path = sandbox_patch_config_path(
        context_runtime_artifacts_root(workdir.parent, _CONTEXT_ID),
        _TASK_ID,
    )

    try:
        await sandbox.start()

        assert patch_config_path.exists() is False
    finally:
        await sandbox.aclose()

    assert patch_config_path.exists() is False


def test_run_namespace_state_write_is_durable_across_reopen(tmp_path: Path) -> None:
    written = FilesystemNamespaceGenerationStore(tmp_path).write_generation(
        _GEN_CONTEXT_ID, _GEN_RUN_ID, _manifest(b"namespace-state-v1")
    )

    reopened = FilesystemNamespaceGenerationStore(tmp_path)

    loaded = reopened.read(_GEN_CONTEXT_ID, _GEN_RUN_ID, (written,))
    assert loaded is not None
    assert loaded.reference == written
    assert _stored_value_graph(loaded) == b"namespace-state-v1"


def test_a_generation_left_out_of_the_lineage_stays_gone_across_reopen(
    tmp_path: Path,
) -> None:
    store = FilesystemNamespaceGenerationStore(tmp_path)
    written = store.write_generation(
        _GEN_CONTEXT_ID, _GEN_RUN_ID, _manifest(b"namespace-state-v1")
    )

    store.retain_lineage(_GEN_CONTEXT_ID, ())
    reopened = FilesystemNamespaceGenerationStore(tmp_path)

    assert reopened.read(_GEN_CONTEXT_ID, _GEN_RUN_ID, (written,)) is None


async def test_malformed_control_payload_raises_contextual_boundary_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    def _malformed_exec_module(msg: BoundaryMessage) -> BoundaryMessage | None:
        if msg.get("type") != "exec_module":
            return None
        return {
            "type": "exec_module_ok",
            "_seq": msg["_seq"],
            "tools": "not-a-list",
        }

    hub = _BoundaryHub(responder=_malformed_exec_module)
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    try:
        await sandbox.start()

        with pytest.raises(SandboxControlProtocolError) as failure:
            await sandbox.exec_module("helper", "value = 1")
    finally:
        await sandbox.aclose()

    error = failure.value
    assert error.operation == "exec_module"
    assert error.location == "perdura.infra.runtime.sandbox.process.SandboxProcess"
    assert error.reason == "control response field 'tools' must be a list"
    assert "tools_type='str'" in error.context
    assert f"task_id={_TASK_ID!r}" in error.context


async def test_media_reference_results_cross_the_boundary_as_data(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    media_reference = {
        "type": "media_ref",
        "path": "/task/image.png",
        "media_type": "image/png",
        "filename": "image.png",
        "sha256": "0" * 64,
        "source_path": "image.png",
    }

    class _Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(
                    result=SyscallResult(value=media_reference)
                ),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del step_id, deadline_at, writes

    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    try:
        await sandbox.start()
        sandbox.set_syscall_handler(_Handler())
        hub.handlers[_TASK_ID](
            _syscall_request_message(operation_id="operation-media", name="file.read")
        )

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            result_message = await hub.wait_for_type("syscall_result")
    finally:
        await sandbox.aclose()

    assert result_message["operation_id"] == "operation-media"
    assert result_message["outcome"]["result"] == {
        "value": media_reference,
        "committed_message_ids": [],
    }


async def test_a_resolved_write_that_rode_an_earlier_message_survives_the_kill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    """A write already resolved and carried on a `syscall_request`
    reaches the Host's `record_resolved_writes` capability while the sandbox
    process is still alive, so a later hard kill of that same process cannot
    undo it. This does not assert "no write is ever lost" -- only that one
    which already rode a message out is durable regardless of what happens to
    the process next.
    """
    carried: list[tuple[StepId, tuple[CapturedFileWrite, ...]]] = []

    class _Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del deadline_at
            carried.append((step_id, writes))

    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    try:
        await sandbox.start()
        sandbox.set_syscall_handler(_Handler())
        message = _syscall_request_message(
            operation_id="operation-write-carry", name="file.read"
        )
        message["resolved_file_writes"] = [
            {
                "operation_id": "write-carried-early",
                "op_name": "file.unlink",
                "path": "/workdir/gone.txt",
                "before_status": "captured",
                "before_text": "gone soon",
                "after_status": "absent",
                "after_text": None,
            }
        ]
        hub.handlers[_TASK_ID](message)

        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await hub.wait_for_type("syscall_result")

        # The Host has already recorded the write -- confirmed before the
        # kill below, not inferred from the kill's absence of effect.
        assert len(carried) == 1
        assert carried[0][1][0].operation_id == OperationId("write-carried-early")

        sandbox.kill_process(reason="exec_step_cancelled")
    finally:
        await sandbox.aclose()

    # The kill does not, and cannot, retract what already reached the Host.
    assert len(carried) == 1


async def test_late_syscall_request_after_close_is_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    invoked: list[OperationId] = []

    class _Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            invoked.append(request.operation_id)
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del step_id, deadline_at, writes

    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    await sandbox.start()
    sandbox.set_syscall_handler(_Handler())
    transport_handler = hub.handlers[_TASK_ID]
    await sandbox.aclose()

    transport_handler(
        _syscall_request_message(operation_id="operation-late", name="file.read")
    )

    assert invoked == []
    assert hub.messages_of_type("syscall_result") == []
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0


async def test_in_flight_syscall_result_after_close_never_reaches_transport(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class _Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            entered.set()
            await release.wait()
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del step_id, deadline_at, writes

    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    await sandbox.start()
    sandbox.set_syscall_handler(_Handler())
    hub.handlers[_TASK_ID](
        _syscall_request_message(operation_id="operation-inflight", name="file.read")
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await entered.wait()

    await sandbox.aclose()
    release.set()

    assert hub.messages_of_type("syscall_result") == []
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0


async def test_closing_a_sandbox_returns_while_an_egress_connection_is_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """Closing drops the sandbox's egress connections instead of waiting on them.

    ``asyncio.Server.wait_closed`` waits for every live connection handler, and
    an egress handler is a proxy parked on a peer. The sandbox that owned those
    connections is killed earlier in the same close, so nothing can still arrive
    for it: the close has to end them, not wait for them.
    """

    hub = _BoundaryHub()
    registry = process_registry
    with TemporaryDirectory() as socket_root:
        # Not `tmp_path`: a Unix socket path has a hard length limit that the
        # per-test temporary directory already exceeds on macOS.
        egress_socket = Path(socket_root) / "task.sock"
        sandbox = await _sandbox(
            tmp_path / "workdir",
            hub,
            registry,
            monkeypatch=monkeypatch,
            child_program=_IDLE_CHILD,
            egress_socket_path=egress_socket,
        )

        await sandbox.start()
        _reader, writer = await asyncio.open_unix_connection(str(egress_socket))
        try:
            # Keep the proxy waiting for the rest of the frame until close returns.
            writer.write(b"\x00")
            await writer.drain()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await sandbox.aclose()
            assert await _reader.read() == b""
        finally:
            writer.close()
            await writer.wait_closed()

    assert not egress_socket.exists()
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0
    assert hub.handlers == {}


async def test_closing_a_sandbox_returns_while_a_syscall_handler_outlives_its_cancel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A close terminates even when the work it drains outlives its cancellation.

    Cancelling a task is a request, not an outcome. Every asynchronous Resource
    driver answers cancellation by recording a terminal fact — see
    ``plugins/builtin/shell/driver.py``'s ``except asyncio.CancelledError``
    branch, which awaits a handle completion — so a cancelled syscall dispatch
    keeps running for as long as that recording takes. Draining it is therefore
    unbounded, and the shield the close runs under denies every caller the
    ability to bound it. The close has to carry its own deadline.
    """

    entered = asyncio.Event()
    released = asyncio.Event()
    cancelling = asyncio.Event()
    resumed = asyncio.Event()
    settled = asyncio.Event()

    class _SettlingHandler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            entered.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelling.set()
                try:
                    await released.wait()
                    resumed.set()
                finally:
                    settled.set()
                raise
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            del step_id, deadline_at, writes

    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    await sandbox.start()
    sandbox.set_syscall_handler(_SettlingHandler())
    hub.handlers[_TASK_ID](
        _syscall_request_message(operation_id="operation-settling", name="file.read")
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await entered.wait()

    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await sandbox.aclose()
        assert cancelling.is_set()
        assert not resumed.is_set()
    finally:
        released.set()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await settled.wait()
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0
    assert hub.handlers == {}


async def test_closing_twice_concurrently_closes_once_and_both_callers_return(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """Two owners closing one sandbox is one close, and both callers return.

    An owner that closes a sandbox whose ``start`` is still in flight produces
    exactly this, and so does ``start``'s own failure branch.
    """

    hub = _BoundaryHub()
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
    )

    await sandbox.start()

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with anyio.create_task_group() as closers:
            closers.start_soon(sandbox.aclose)
            closers.start_soon(sandbox.aclose)

    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0
    assert hub.handlers == {}


async def test_closing_a_sandbox_whose_handshake_never_completed_terminates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A close issued against a pending handshake settles both it and ``start``."""

    hub = _BoundaryHub(ready=False)
    registry = process_registry
    sandbox = await _sandbox(
        tmp_path / "workdir",
        hub,
        registry,
        monkeypatch=monkeypatch,
        child_program=_IDLE_CHILD,
        silence_timeout=300.0,
    )

    start_task = asyncio.create_task(sandbox.start())
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while _TASK_ID not in hub.handlers or sandbox.pid is None:
            await asyncio.sleep(0.05)

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await sandbox.aclose()

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        settled = await asyncio.gather(start_task, return_exceptions=True)

    assert isinstance(settled[0], BaseException)
    assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
    assert registry.live_count == 0
    assert hub.handlers == {}


class _ShmCreationRecordingHub(ZMQHub):
    """The real transport, recording every segment the sandbox announces."""

    def __init__(self) -> None:
        super().__init__()
        self.created_purposes: dict[str, str] = {}

    def register(
        self, task_id: str, handler: Callable[[BoundaryMessage], None]
    ) -> SandboxPeerCapability:
        def _recording(msg: BoundaryMessage) -> None:
            if msg.get("type") == "shm_created":
                self.created_purposes[str(msg["uid"])] = str(msg["purpose"])
            handler(msg)

        return super().register(task_id, _recording)


async def _live_sandbox(
    runtime_root: Path,
    hub: ZMQHub,
    registry: ProcessRegistry,
    *,
    context_id: ContextId = _CONTEXT_ID,
    process_boundary: ResolvedProcessBoundary | None = None,
    shared_blob_owners_root: Path | None = None,
) -> SandboxProcess:
    runtime_root.mkdir(parents=True, exist_ok=True)
    boundary = process_boundary or _managed_boundary()
    prepared = await compile_sandbox_process_launch(
        process_registry=registry,
        workdir=runtime_root,
        context_id=context_id,
        run_id=_RUN_ID,
        boundary=boundary,
        runtime_root=runtime_root / "runtime",
        environment_root=runtime_root / "environment",
        media_inputs_root=runtime_root / "runtime" / "media-inputs",
        private_root=runtime_root / ".perdura",
    )
    return SandboxProcess(
        SandboxLaunchConfig(
            task_dotenv=prepared.task_dotenv,
            python_runtime_source=prepared.python_runtime_source,
            filesystem_sources=prepared.plan.sources,
            filesystem_bindings=prepared.plan.bindings,
            filesystem_ownership=prepared.plan.ownership,
            network_admission=NoTaskNetworkEffects(),
            sandbox_profile=prepared.plan.profile,
            handle_classes=HandleClassRegistry(),
            host_environment=prepared.host_environment,
            environment_root=runtime_root / "environment",
            runtime_artifacts_root=runtime_root / "runtime",
            media_inputs_root=(runtime_root / "runtime") / "media-inputs",
            workdir=runtime_root,
            private_root=runtime_root / ".perdura",
            shared_blob_owners_root=shared_blob_owners_root,
            context_id=context_id,
            run_id=_RUN_ID,
            security_config=SecurityConfig(sandbox_silence_timeout=30.0),
            runtime_identity=_TASK_ID,
            zmq_hub=hub,
            silence_timeout=30.0,
            process_boundary=boundary,
            process_registry=registry,
            venv_python=Path(sys.executable),
            sandbox_ctx_setter_spec=CallableBindingSpec(
                module="perdura.abi.execution.current_context",
                callable="set_sandbox_ctx",
            ),
        )
    )


async def test_successful_sandbox_close_retires_its_allocation_domain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    owners = tmp_path / "owners"
    hub = ZMQHub()
    sandbox = await _live_sandbox(
        tmp_path / "live", hub, process_registry, shared_blob_owners_root=owners
    )
    try:
        for _ in range(2):
            await sandbox.start()
            assert len(tuple(owners.iterdir())) == 1
            await sandbox.aclose()
            assert sandbox.lifecycle_state is SandboxProcessState.CLOSED
            assert tuple(owners.iterdir()) == ()
    finally:
        await sandbox.aclose()
        await hub.stop()


class _PlainSandboxSyscalls:
    """No-op syscall edge for code that makes no external calls."""

    async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
        raise AssertionError(f"unexpected syscall from plain code: {request.name}")

    async def record_resolved_writes(
        self,
        *,
        step_id: StepId,
        deadline_at: OccurredAt,
        writes: tuple[CapturedFileWrite, ...],
    ) -> None:
        del step_id, deadline_at, writes


def _code_run_context(
    context_id: ContextId, root: Path
) -> Callable[[], Awaitable[CodeRunContextBinding]]:
    """A fixed ``me`` binding for CodeRuns started outside a Context host."""

    async def binding() -> CodeRunContextBinding:
        return CodeRunContextBinding(
            context_id=context_id,
            instructions="",
            workspace=root,
            agentdir=root,
            userdir=root,
            dashboard_channel_id=operator_channel_id(context_id),
        )

    return binding


def _segment_exists(uid: str) -> bool:
    shm_name, _, _ = decode_uid(uid)
    try:
        segment = open_shared_memory(
            name=shm_name, namespace=shm_name.rsplit("_", 1)[0]
        )
    except FileNotFoundError:
        return False
    segment.close()
    return True


async def test_native_code_submission_settles_through_the_live_sandbox(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    owner = ContextId("personal")
    root = tmp_path / "instance"
    hub = ZMQHub()
    sandbox = await _live_sandbox(
        tmp_path / "code", hub, process_registry, context_id=owner
    )
    entered = anyio.Event()
    release = anyio.Event()
    origins: list[CodeRunOperationOrigin] = []

    class GatedSend:
        async def execute(
            self,
            request: SyscallRequest,
            *,
            operation_id: OperationId,
            origin: OperationOrigin,
            step_id: StepId,
            deadline: LocalDeadline,
            step_index: int | None = None,
        ) -> RecordedSyscallSuccess:
            del step_id, deadline, step_index
            assert isinstance(origin, CodeRunOperationOrigin)
            if request.name == ContextHostOperation.SEND:
                if not entered.is_set():
                    origins.append(origin)
                    entered.set()
                    await release.wait()
                    # The gated send only has to stay in flight; the Context
                    # it names is not authorized for it at this point.
                    return RecordedSyscallSuccess(
                        result=SyscallResult(value={"message_id": "gated"})
                    )
                message_id = await opened.conversation.send_from_code_operation(
                    owner,
                    origin,
                    operation_id,
                    ContextSendRequest.model_validate(request.arguments),
                )
                return RecordedSyscallSuccess(
                    result=SyscallResult(value={"message_id": str(message_id)})
                )
            raise AssertionError(f"unexpected syscall name={request.name!r}")

        async def build_context(self, **kwargs: object) -> Never:
            raise AssertionError(f"Unexpected hook request: {kwargs.keys()}")

    async def complete_inference(run: RunRecord) -> None:
        assert run.phase is RunPhase.SUCCEEDED
        assert not run.step_ids

    values = FilesystemPythonValueRepository(context_store_root(root, owner))
    released = anyio.Event()

    @asynccontextmanager
    async def resident(
        first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[CallbackCodeRuns]:
        assert first_submission.context_id == file_policy.context_id == owner
        try:
            await sandbox.start()
            yield CallbackCodeRuns(
                ResidentCodeRunExecutor(
                    first_submission.context_id,
                    sandbox,
                    values,
                    lambda: OccurredAt(time.time()),
                    _code_run_context(owner, root),
                )
            )
        finally:
            with anyio.CancelScope(shield=True):
                await sandbox.aclose()
                released.set()

    try:
        async with native_external_runs(root) as opened:
            contexts = opened.contexts
            created = await opened.client.post(
                "/api/v1/contexts",
                headers={"Idempotency-Key": "sandbox-invoice-handoff"},
                json={
                    "instructions": "Invoices",
                    "spec": {"model_id": "model", "mcp_servers": []},
                },
            )
            assert created.status_code == 200, created.text
            workspace = ContextCreated.model_validate_json(created.content).context_id
            sandbox.bind_python_value_repository(values)
            sandbox.set_syscall_handler(
                RecordedSandboxSyscallDispatcher(
                    approval_grants=HostApprovalGrants(),
                    context_id=owner,
                    run_id=None,
                    access=contexts,
                    executor=GatedSend(),
                    argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
                    visible_tool_owner=lambda _: None,
                    result_authority=lambda _: MessageAuthority.RUNTIME,
                    hook_registry=RuntimeHookRegistry(),
                    clock=lambda: OccurredAt(time.time()),
                    origin_resolver=step_operation_origin,
                    value_repository=values,
                )
            )

            code_submitted = anyio.Event()
            inference_ids: list[OperationId] = []
            route_inferences: list[OperationId] = []
            route_anchor = MessageId("dashboard-invoice-handoff")

            async def infer(state: ContextState, execution: InferenceExecution) -> None:
                origin = execution.admission.origin
                if execution.admission.maintenance:
                    maintained = await submit_model_code(
                        opened.commands,
                        context_id=owner,
                        inference_id=origin.operation_id,
                        inference_origin=origin,
                        maintenance=True,
                        goal_revision=state.code_runs.goal_revision.value,
                        completion=ModelCompletion(
                            usage=UsageMetrics(),
                            finish_reason="tool_calls",
                            tool_calls=(
                                ModelToolCall(
                                    name="code",
                                    call_id="edit-history",
                                    arguments={
                                        "code": "'The invoice is still under review.'"
                                    },
                                ),
                            ),
                        ),
                        occurred_at=OccurredAt(time.time()),
                        admission_deadline=create_local_deadline(
                            RUNTIME_OBSERVATION_BUDGET_SECONDS
                        ),
                        turn=0,
                    )
                    # The inference waits for its code, then ends on a turn
                    # without a call; that end publishes the revision.
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        while not any(
                            item.claim.code_run_id == maintained.code_run_id
                            for item in (
                                await contexts.current(owner)
                            ).code_runs.settled
                        ):
                            await anyio.sleep(0.05)
                    await record_inference_end(
                        opened.commands,
                        context_id=owner,
                        inference_id=origin.operation_id,
                        inference_origin=origin,
                        goal_revision=state.code_runs.goal_revision.value,
                        completion=ModelCompletion(
                            content="Curated.",
                            usage=UsageMetrics(),
                            finish_reason="stop",
                        ),
                        occurred_at=OccurredAt(time.time()),
                        admission_deadline=create_local_deadline(
                            RUNTIME_OBSERVATION_BUDGET_SECONDS
                        ),
                        turn=1,
                    )
                    return
                assert state.code_runs.running
                assert not release.is_set()
                if origin.input_message_id == route_anchor:
                    now = OccurredAt(time.time())
                    await submit_model_code(
                        opened.commands,
                        context_id=owner,
                        inference_id=origin.operation_id,
                        inference_origin=origin,
                        goal_revision=state.code_runs.goal_revision.value,
                        completion=ModelCompletion(
                            usage=UsageMetrics(),
                            finish_reason="tool_calls",
                            tool_calls=(
                                ModelToolCall(
                                    name="code",
                                    call_id="call-judgment",
                                    arguments={
                                        "code": (
                                            "from perdura.abi.tool.agent_handle import AgentHandle\n"
                                            f"target = AgentHandle(context_id={str(workspace)!r})\n"
                                            "receipt = await target.send('Check the invoice')\n"
                                            "assert receipt\n"
                                            "raise NeedsDecision('Pick an invoice')"
                                        )
                                    },
                                ),
                            ),
                        ),
                        occurred_at=now,
                        admission_deadline=create_local_deadline(
                            RUNTIME_OBSERVATION_BUDGET_SECONDS
                        ),
                        conversation_anchor=origin.input_message_id,
                    )
                    route_inferences.append(origin.operation_id)
                    code_submitted.set()
                    return
                prompt = render_inference_prompt(state, execution, origin).snapshot
                assert prompt.context_segments is not None
                assert "How is the task going?" in prompt.context_segments.volatile
                assert prompt.current_inbox_message_ids == (origin.input_message_id,)
                inference_ids.append(origin.operation_id)
                # Ending the inference ends this call: the supervisor stops an
                # execution once its inference is terminal.
                await record_inference_end(
                    opened.commands,
                    context_id=owner,
                    inference_id=origin.operation_id,
                    goal_revision=state.code_runs.goal_revision.value,
                    completion=ModelCompletion(
                        content="Still working",
                        finish_reason="stop",
                        usage=UsageMetrics(),
                    ),
                    occurred_at=OccurredAt(time.time()),
                    admission_deadline=create_local_deadline(
                        RUNTIME_OBSERVATION_BUDGET_SECONDS
                    ),
                    inference_origin=origin,
                )

            async with build_native_scheduler(
                contexts,
                root,
                complete_inference,
                owner=owner,
                code_runtime_factory=resident,
                execute_inference=infer,
            ) as supervisor:
                await supervisor.start(owner)
                now = OccurredAt(time.time())
                receipt = await submit_model_code(
                    opened.commands,
                    context_id=owner,
                    inference_id=OperationId("inference-code"),
                    goal_revision=0,
                    completion=ModelCompletion(
                        usage=UsageMetrics(),
                        finish_reason="tool_calls",
                        tool_calls=(
                            ModelToolCall(
                                name="code",
                                call_id="call-code",
                                arguments={
                                    "code": (
                                        "from perdura.abi.tool.agent_handle import AgentHandle\n"
                                        f"target = AgentHandle(context_id={str(workspace)!r})\n"
                                        "await target.send('Prepare the invoice')\n"
                                        "42"
                                    )
                                },
                            ),
                        ),
                    ),
                    occurred_at=now,
                    admission_deadline=create_local_deadline(
                        RUNTIME_OBSERVATION_BUDGET_SECONDS
                    ),
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                current = await contexts.current(owner)
                assert current.code_runs.running
                assert current.code_runs.running[0].code_run_id == receipt.code_run_id
                assert origins == [
                    CodeRunOperationOrigin(
                        claim_message_id=current.code_runs.running[0].claim_id
                    )
                ]
                assert not current.code_runs.settled
                anchor = MessageId("dashboard-code-status-request")
                await opened.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId("dashboard-code-status"),
                        name=POST_MESSAGE,
                        data=PostCommunicationMessage(
                            channel_id=operator_channel_id(owner),
                            sender_endpoint_id=dashboard_endpoint_id(owner),
                            content=TextMessageContent(
                                kind=MessageContentKind.TEXT,
                                text="How is the task going?",
                            ),
                            attachments=(),
                            message_id=anchor,
                            occurred_at=OccurredAt(time.time()),
                            reply_to=None,
                            origin=None,
                        ),
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
                await opened.conversation.dispatch_pending_context_conversation(owner)
                subscription = contexts.subscribe(owner)
                try:
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        while True:
                            replied = await contexts.current(owner)
                            answered = [
                                fact
                                for fact in inference_read_facts(replied)
                                if inference_ids
                                and fact.inference_id
                                == InferenceAddress(str(inference_ids[0]))
                                and fact.settled_at is not None
                            ]
                            if answered:
                                break
                            await subscription.receive()
                finally:
                    await subscription.aclose()
                await opened.conversation.dispatch_pending_context_conversation(owner)
                replied = await contexts.current(owner)
                assert answered[0].phase is RunPhase.SUCCEEDED
                assert replied.code_runs.admissions_reading(anchor)
                await opened.commands.submit(
                    owner,
                    Command(
                        command_id=CommandId("dashboard-invoice-handoff"),
                        name=POST_MESSAGE,
                        data=PostCommunicationMessage(
                            channel_id=operator_channel_id(owner),
                            sender_endpoint_id=dashboard_endpoint_id(owner),
                            content=TextMessageContent(
                                kind=MessageContentKind.TEXT,
                                text=worth_folding("Check an invoice"),
                            ),
                            attachments=(),
                            message_id=route_anchor,
                            occurred_at=OccurredAt(time.time()),
                            reply_to=None,
                            origin=None,
                        ),
                    ),
                    deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
                await opened.conversation.dispatch_pending_context_conversation(owner)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await code_submitted.wait()
                assert not release.is_set()
                subscription = contexts.subscribe(owner)
                try:
                    release.set()
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        while True:
                            state = await contexts.current(owner)
                            # Idle Maintenance below is asked for once, so the
                            # inference that submitted the second code must
                            # have ended too; its end is a later record.
                            last = state.code_runs.admissions[-1].lifecycle
                            print(
                                "D1A-PROBE",
                                len(state.code_runs.settled),
                                last is not None
                                and last.terminal_message_id is not None,
                                flush=True,
                            )
                            if (
                                len(state.code_runs.settled) == 2
                                and last is not None
                                and last.terminal_message_id is not None
                            ):
                                break
                            await subscription.receive()
                finally:
                    await subscription.aclose()
                assert not state.steps
                subscription = contexts.subscribe(owner)
                try:
                    await opened.conversation.reconcile_idle_maintenance(
                        owner, OccurredAt(time.time() + 3600)
                    )
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        while not (
                            await contexts.current(owner)
                        ).context_sections.head.published_version:
                            await subscription.receive()
                finally:
                    await subscription.aclose()
            assert released.is_set()
        async with native_external_runs(root, recover=True) as recovered:
            state = await recovered.contexts.snapshot(owner)
            submission = await read_model_inference(
                recovered.contexts,
                context_id=owner,
                inference_id=OperationId("inference-code"),
            )
            assert submission is not None
            assert submission.receipt == receipt
            assert submission.completion.tool_calls[0].call_id == "call-code"
            reply = await read_model_inference(
                recovered.contexts,
                context_id=owner,
                inference_id=inference_ids[0],
            )
            assert reply is not None
            assert reply.receipt is None
            assert reply.completion.content == "Still working"
            # The model's text is its own: nothing answers the request.
            assert not any(
                item.reply_to == anchor for item in state.communication.all_messages()
            )
            assert [note.text for note in state.code_runs.notes] == [
                "Still working",
                "Curated.",
            ]
            # The two released CodeRuns run at once, so either may settle first.
            *released_runs, maintenance = state.code_runs.settled
            (settlement,) = (
                item
                for item in released_runs
                if item.claim.code_run_id == receipt.code_run_id
            )
            (judgment,) = (item for item in released_runs if item is not settlement)
            assert maintenance.outcome is CodeRunOutcome.SUCCEEDED, maintenance.detail
            assert maintenance.value_excerpt == repr(
                "The invoice is still under review."
            )
            assert state.context_sections.head.published_version > 0
            assert any(
                str(route_anchor) in item.sources
                for item in state.context_sections.tail
            )
            for terminal in (settlement, judgment):
                (sent,) = tuple(
                    record
                    for record in state.operations.operations
                    if record.request.name == ContextHostOperation.SEND
                    and record.origin
                    == CodeRunOperationOrigin(claim_message_id=terminal.claim.claim_id)
                )
                assert sent.run_id is None
                assert sent.outcome is OperationOutcome.SUCCEEDED
            route = await read_model_inference(
                recovered.contexts, context_id=owner, inference_id=route_inferences[0]
            )
            assert route is not None and route.receipt is not None
            (handoff_record,) = tuple(
                record
                for record in state.operations.operations
                if record.request.name == ContextHostOperation.SEND
                and record.origin
                == CodeRunOperationOrigin(claim_message_id=judgment.claim.claim_id)
            )
            assert handoff_record.origin == CodeRunOperationOrigin(
                claim_message_id=judgment.claim.claim_id
            )
            assert handoff_record.outcome is OperationOutcome.SUCCEEDED
            assert judgment.claim.code_run_id == route.receipt.code_run_id
            target = await recovered.contexts.current(workspace)
            assert handoff_record.result is not None
            send_result = handoff_record.result.value
            assert isinstance(send_result, dict) and isinstance(
                send_result.get("message_id"), str
            )
            posted_handoff = target.communication.posted_message(
                MessageId(str(send_result["message_id"]))
            )
            assert posted_handoff.sender_endpoint_id == context_endpoint_id(owner)
            assert posted_handoff.content == TextMessageContent(
                kind=MessageContentKind.TEXT, text="Check the invoice"
            )
            assert judgment.outcome is CodeRunOutcome.NEEDS_DECISION
            assert judgment.conversation_reply_to == route_anchor
            assert settlement.claim.code_run_id == receipt.code_run_id
            assert settlement.outcome is CodeRunOutcome.SUCCEEDED
            assert isinstance(settlement.result, PythonValueRef)
            assert materialize_python_value(values.read(settlement.result)) == 42
    finally:
        await sandbox.aclose()
        await hub.stop()


async def test_managed_code_reuses_one_live_python_process(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    hub = ZMQHub()
    sandbox = await _live_sandbox(tmp_path / "code", hub, process_registry)
    sandbox.set_syscall_handler(_PlainSandboxSyscalls())
    try:
        await sandbox.start()
        pid = sandbox.pid
        assert pid is not None
        context = await _code_run_context(_CONTEXT_ID, tmp_path)()
        initializing = sandbox.run_code(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("initialize"),
                ordinal=0,
            ),
            canonical_code=(
                "import asyncio\n"
                "values = await asyncio.gather(\n"
                "    asyncio.sleep(0, result=args['initial']), asyncio.sleep(0, result=2)\n"
                ")\n"
                "len(values)\n"
            ),
            context=context,
            code_preparation=CodeRuntimePreparation(
                args=encoded_python_value({"initial": 40})
            ),
        )
        reusing = sandbox.run_code(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("reuse"),
                ordinal=1,
            ),
            canonical_code=(
                "await asyncio.sleep(0, result=sum(values) + args['offset'])\n"
            ),
            context=context,
            code_preparation=CodeRuntimePreparation(
                args=encoded_python_value({"offset": 1})
            ),
        )
        initialized = await initializing
        reused = await reusing
        assert initialized.exit is CodeRunExit.SUCCEEDED
        assert materialize_python_value(initialized.value) == 2
        assert reused.exit is CodeRunExit.SUCCEEDED
        assert materialize_python_value(reused.value) == 43
        next_code = await sandbox.run_code(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("inputs-are-per-code-run"),
                ordinal=2,
            ),
            canonical_code="assert args == {}\nsum(values)",
            code_preparation=CodeRuntimePreparation(args=encoded_python_value({})),
            context=context,
        )
        assert next_code.exit is CodeRunExit.SUCCEEDED
        assert materialize_python_value(next_code.value) == 42
        values = FilesystemPythonValueRepository(tmp_path / "values")
        execute = ResidentCodeRunExecutor(
            _CONTEXT_ID,
            sandbox,
            values,
            lambda: OccurredAt(time.time()),
            _code_run_context(_CONTEXT_ID, tmp_path),
        )
        identity = CodeRunId("read-resident-values")
        settlement = await execute(
            CodeRunSubmission(
                context_id=_CONTEXT_ID,
                code_run_id=identity,
                canonical_code="sum(values) * args['factor']",
                inputs=CodeRuntimePreparation(args=encoded_python_value({"factor": 2})),
            ),
            CodeRunClaim(
                context_id=_CONTEXT_ID,
                code_run_id=identity,
                claim_id=MessageId("read-resident-values-claimed"),
            ),
        )
        assert settlement.outcome is CodeRunOutcome.SUCCEEDED
        assert isinstance(settlement.result, PythonValueRef)
        assert materialize_python_value(values.read(settlement.result)) == 84
        judgment_id = CodeRunId("request-judgment")
        judgment = await execute(
            CodeRunSubmission(
                context_id=_CONTEXT_ID,
                code_run_id=judgment_id,
                canonical_code=(
                    "raise NeedsDecision('Choose an invoice', evidence=['invoice-v1'])"
                ),
                inputs=CodeRuntimePreparation(args=encoded_python_value({})),
            ),
            CodeRunClaim(
                context_id=_CONTEXT_ID,
                code_run_id=judgment_id,
                claim_id=MessageId("judgment-claimed"),
            ),
        )
        assert judgment.outcome is CodeRunOutcome.NEEDS_DECISION
        assert judgment.decision is not None
        assert judgment.decision.reason == "Choose an invoice"
        assert judgment.decision.evidence == (MessageId("invoice-v1"),)
        assert sandbox.pid == pid
        checkpoint = await sandbox.dump_current_task_namespace()
        assert checkpoint is not None
        generation = decode_generation(checkpoint)
        assert not generation.handle_bindings
        await sandbox.aclose()

        restored = await _live_sandbox(tmp_path / "restored", hub, process_registry)
        restored.set_syscall_handler(_PlainSandboxSyscalls())
        try:
            await restored.start()
            await restored.restore_current_task_namespace(
                encode_namespace_restore(generation, handles=())
            )
            recovered = await restored.run_code(
                submission=SandboxSubmission(
                    kind=SandboxSubmissionKind.CODE_RESOURCE,
                    token=SubmissionToken("recover"),
                    ordinal=0,
                ),
                canonical_code="sum(values)\n",
                context=await _code_run_context(_CONTEXT_ID, tmp_path)(),
                code_preparation=CodeRuntimePreparation(args=encoded_python_value({})),
            )
            assert recovered.exit is CodeRunExit.SUCCEEDED
            assert materialize_python_value(recovered.value) == 42
        finally:
            await restored.aclose()
    finally:
        await sandbox.aclose()
        await hub.stop()


async def test_a_death_between_turns_names_the_code_that_ran_last(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    hub = ZMQHub()
    root = tmp_path / "code"
    sandbox = await _live_sandbox(root, hub, process_registry)
    sandbox.set_syscall_handler(_PlainSandboxSyscalls())
    core_dump_root(root / "runtime", _TASK_ID).mkdir(parents=True)
    # The code that started first runs last: the second only wakes it and waits.
    sources = {
        "resumed-last": """\
import asyncio
import contextvars
import signal
woken = asyncio.Event()
await woken.wait()
asyncio.get_running_loop().call_soon(
    signal.raise_signal, signal.SIGABRT, context=contextvars.Context()
)
await asyncio.Event().wait()
""",
        "started-last": """\
woken.set()
await asyncio.Event().wait()
""",
    }
    try:
        await sandbox.start()
        context = await _code_run_context(_CONTEXT_ID, tmp_path)()
        outcomes = await asyncio.gather(
            *(
                sandbox.run_code(
                    submission=SandboxSubmission(
                        kind=SandboxSubmissionKind.CODE_RESOURCE,
                        token=SubmissionToken(name),
                        ordinal=ordinal,
                    ),
                    canonical_code=source,
                    context=context.model_copy(update={"code_run_id": name}),
                    code_preparation=CodeRuntimePreparation(
                        args=encoded_python_value({})
                    ),
                )
                for ordinal, (name, source) in enumerate(sources.items())
            ),
            return_exceptions=True,
        )
    finally:
        await sandbox.aclose()
        await hub.stop()

    assert all(isinstance(outcome, SandboxCrashError) for outcome in outcomes), outcomes
    dump = CoreDump.model_validate_json(
        core_dump_path(root / "runtime", _TASK_ID).read_text(encoding="utf-8")
    )
    assert dump.code_run_id == "resumed-last"
    assert dump.traceback is not None
    assert "<coderun:resumed-last>" in dump.traceback


@pytest.mark.parametrize(
    "strict",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                sys.platform != "darwin", reason="Seatbelt platform"
            ),
        ),
    ],
)
@pytest.mark.parametrize("blob_namespace", ["A" * 22, "A-_" * 7 + "A"])
async def test_segments_the_sandbox_hands_over_are_released_once_consumed(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    strict: bool,
    blob_namespace: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each CodeRun namespace generation and finish payload leave no segment behind.

    A live Context produces one namespace-generation segment per snapshot and one
    finish-payload segment per returned value. Once the Host has read one, nothing may
    keep it alive until the process closes, or a long Task exhausts the shared
    memory filesystem.
    """

    random_token = secrets.token_urlsafe

    def task_token(nbytes: int | None = None) -> str:
        return blob_namespace if nbytes == 16 else random_token(nbytes)

    monkeypatch.setattr(secrets, "token_urlsafe", task_token)
    hub = _ShmCreationRecordingHub()
    sandbox = await _live_sandbox(
        tmp_path / "live",
        hub,
        process_registry,
        process_boundary=SHARED_LOOPBACK_BOUNDARY if strict else None,
    )
    sandbox.set_syscall_handler(_PlainSandboxSyscalls())
    try:
        await sandbox.start()
        context = await _code_run_context(_CONTEXT_ID, tmp_path)()
        await sandbox.run_code(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("bind"),
                ordinal=0,
            ),
            canonical_code="value = 41\nresult = value + 1\n",
            code_preparation=CodeRuntimePreparation(args=encoded_python_value({})),
            context=context,
        )
        first_snapshot = await sandbox.dump_current_task_namespace()
        finishing = await sandbox.run_code(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("finish"),
                ordinal=1,
            ),
            canonical_code="result\n",
            code_preparation=CodeRuntimePreparation(args=encoded_python_value({})),
            context=context,
        )
        second_snapshot = await sandbox.dump_current_task_namespace()
        surviving = {
            uid: purpose
            for uid, purpose in hub.created_purposes.items()
            if _segment_exists(uid)
        }
        announced = sorted(hub.created_purposes.values())
    finally:
        await sandbox.aclose()
        await hub.stop()

    assert finishing.exit is CodeRunExit.SUCCEEDED
    assert materialize_python_value(finishing.value) == 42
    assert first_snapshot is not None
    assert second_snapshot is not None
    assert announced == [
        "finish_payload",
        "namespace_generation",
        "namespace_generation",
    ]
    assert surviving == {}


pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.sandbox"),
]


@pytest.mark.parametrize(
    ("handle_source", "result"),
    [
        pytest.param(
            "from perdura.plugins.builtin.web.driver import WebDownloadHandle\n"
            "handle = WebDownloadHandle(operation_id='shared-operation', download_id='download')",
            "/tmp/download",
            id="download",
        ),
        pytest.param(
            "from perdura.plugins.builtin.shell.driver import ShellInvocationHandle\n"
            "handle = ShellInvocationHandle(operation_id='shared-operation', invocation_id='shell')",
            {"stdout": "42", "stderr": "", "exit_code": 0},
            id="shell",
        ),
    ],
)
async def test_cancelling_one_live_handle_wait_keeps_the_other_waiter(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    handle_source: str,
    result: str | dict[str, str | int],
) -> None:
    hub = ZMQHub()
    sandbox = await _live_sandbox(tmp_path / "code", hub, process_registry)
    reads: list[SandboxSyscallRequest] = []
    release = anyio.Event()

    class SharedResult(_PlainSandboxSyscalls):
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            if request.name == "tool.result":
                return SandboxSyscallReply(
                    operation_id=request.operation_id,
                    outcome=RecordedSyscallSuccess(result=SyscallResult(value=None)),
                )
            if request.name != "operation.result.read":
                return await super().__call__(request)
            reads.append(request)
            if len(reads) == 3:
                release.set()
            assert request.arguments["settle_seconds"] is None
            await release.wait()
            value = {"kind": "succeeded", "result": {"value": result}}
            return SandboxSyscallReply(
                operation_id=request.operation_id,
                outcome=RecordedSyscallSuccess(result=SyscallResult(value=value)),
            )

    sandbox.set_syscall_handler(SharedResult())
    try:
        await sandbox.start()
        outcome = await sandbox.run_code(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.CODE_RESOURCE,
                token=SubmissionToken("two-handle-waiters"),
                ordinal=0,
            ),
            canonical_code=f"""\
import asyncio
{handle_source}

async def wait(started):
    started.set()
    return await handle

first_started = asyncio.Event()
second_started = asyncio.Event()
first = asyncio.create_task(wait(first_started))
second = asyncio.create_task(wait(second_started))
await first_started.wait()
await second_started.wait()
first.cancel()
try:
    await first
except asyncio.CancelledError:
    pass
else:
    raise AssertionError("The first wait was not cancelled")

# A third waiter starts after the cancellation; its read releases the result.
third = asyncio.create_task(wait(asyncio.Event()))
value = await second
assert await third == value
value
""",
            code_preparation=CodeRuntimePreparation(args=encoded_python_value({})),
            context=await _code_run_context(_CONTEXT_ID, tmp_path)(),
        )
        assert outcome.exit is CodeRunExit.SUCCEEDED, outcome.detail
        assert materialize_python_value(outcome.value) == result
        assert all(read.arguments["settle_seconds"] is None for read in reads)
        assert {read.arguments["operation_id"] for read in reads} == {
            "shared-operation"
        }
        assert len({read.operation_id for read in reads}) == 3
    finally:
        release.set()
        await sandbox.aclose()
        await hub.stop()
