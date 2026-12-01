"""Behaviour of the wired tool-use hook subset.

Every clause installs an explicit admission document through the Host boundary.
The resulting hook bindings are exercised by driving real agent tool calls through the recorded
syscall dispatcher.
"""

from __future__ import annotations

import base64
import json
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot
from helpers.conversation_state import conversation_of
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.python_values import InMemoryPythonValueRepository
from helpers.sandbox_process_launch import (
    bootstrap_peer,
    compile_sandbox_process_launch,
)
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox import SandboxPeerCapability
from perdura.abi.execution.syscall import (
    OperationOrigin,
    OperationOutcome,
    OperationPhase,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SandboxSyscallRequest,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import HOOK_TIMEOUT_SECONDS
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    PluginHookDocument,
    PluginHookSurfaceDocument,
)
from perdura.abi.plugin.hooks import (
    Hook,
    HookInput,
    HookPhase,
    HookRefusal,
    HookResult,
    SelectedHook,
    ToolPostUseHookInput,
    ToolPreUseHookInput,
)
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
    ToolClassSpec,
)
from perdura.abi.plugin.surfaces import PluginSurface
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    RecordedSandboxSyscallDispatcher,
    SandboxSyscallExecutor,
    ToolPostUseHookContractViolation,
    step_operation_origin,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
from perdura.infra.runtime.sandbox.process_ipc import handle_syscall
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.current_state import (
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import Command, CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt, MessageLog
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    decide_record_execution_started,
    decide_record_failure,
    decide_record_request,
    decide_record_success,
)
from perdura.kernel.syscall.definitions import syscall_message_definitions
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    RunId,
    StepId,
    StepSeq,
)

if TYPE_CHECKING:
    from loguru import Message as LogMessage

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_PROCESS_REGISTRY: ProcessRegistry | None = None


@pytest.fixture(autouse=True)
def _bind_process_registry(process_registry: ProcessRegistry) -> Iterator[None]:
    global _PROCESS_REGISTRY
    _PROCESS_REGISTRY = process_registry
    try:
        yield
    finally:
        _PROCESS_REGISTRY = None


def _required_process_registry() -> ProcessRegistry:
    if _PROCESS_REGISTRY is None:
        raise RuntimeError(
            "test_hook_tool_use_subset requires process_registry fixture"
        )
    return _PROCESS_REGISTRY


_STEP_ID = StepId("step-1")
_STEP_INDEX = StepSeq(0)
_WRITE_TOOL = "file.replace"
_OTHER_TOOL = "file.show"


def _message_definitions() -> EffectiveMessageDefinitionRegistry:
    bootstrap = MessageDefinitionRegistry()
    for definition in syscall_message_definitions(reduce_syscall_message):
        bootstrap.register(definition)
    bootstrap.close()
    definitions, _installer = compose_effective_message_definition_registry(bootstrap)
    return definitions


def _initial_state() -> ContextState:
    record = ContextRecord(
        context_id=_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Hook integration Context",
        goal="Exercise recorded tool hooks",
        lifecycle=ContextLifecycle.OPEN,
        opened_message_id=MessageId("context-opened"),
    )
    run = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            operation_id=OperationId("run-admitted"),
        ),
        responsible_endpoint_id=EndpointId("context:context-1"),
        driver=LlmDriverSpec(description="Hook integration test"),
        configuration=resolve_context(ContextLineage(nodes=(record,))),
        step_ids=(_STEP_ID,),
        attempt=AttemptOrdinal(1),
        phase=RunPhase.RUNNING,
        system_recovery_ceiling=3,
    )
    step = StepProjection(
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        step_id=_STEP_ID,
        seq=_STEP_INDEX,
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("step-started-1"),
        started_at=OccurredAt(0.5),
        inbox_message_ids=(),
    )
    return ContextState(
        record=record,
        runs=(run,),
        steps=(step,),
        conversation=conversation_of((step,)),
    )


@dataclass
class _MessageLogAccess:
    """Real reducers over one real Context message log."""

    log: MessageLog
    state: ContextState = field(default_factory=_initial_state)
    commit_lock: anyio.Lock = field(default_factory=anyio.Lock)

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != _CONTEXT_ID:
            raise ValueError(f"Unexpected Context: {context_id!r}")
        return self.state

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if context_id != _CONTEXT_ID:
            raise ValueError(f"Unexpected Context: {context_id!r}")
        del deadline
        async with self.commit_lock:
            messages = _decide(command, self.state)
            operations = self.state.operations
            for message in messages:
                operations = reduce_syscall_message(operations, message)
            resulting_position = LogPosition(self.state.log_position + len(messages))
            resulting_state = self.state.model_copy(
                update={
                    "operations": operations,
                    "log_position": resulting_position,
                }
            )
            receipt = await self.log.commit_batch(
                command_id=command.command_id,
                command_name=command.name,
                command_fingerprint=CommandFingerprint("a" * 64),
                messages=messages,
                state_plan=plan_context_state_commit(
                    self.state,
                    resulting_state,
                    resulting_position=resulting_position,
                    owner_id=ActorStateOwnerId(str(_CONTEXT_ID)),
                ),
            )
            self.state = resulting_state
            return receipt


def _decide(command: Command, state: ContextState) -> tuple[Message, ...]:
    if command.name == RECORD_SYSCALL_REQUEST:
        return decide_record_request(
            RecordSyscallRequest.model_validate(command.data),
            origin_is_active=True,
        )
    if command.name == RECORD_SYSCALL_EXECUTION_STARTED:
        return decide_record_execution_started(
            RecordSyscallExecutionStarted.model_validate(command.data),
            state.operations,
        )
    if command.name == RECORD_SYSCALL_SUCCESS:
        return decide_record_success(
            RecordSyscallSuccess.model_validate(command.data),
            state.operations,
        )
    if command.name == RECORD_SYSCALL_FAILURE:
        return decide_record_failure(
            RecordSyscallFailure.model_validate(command.data),
            state.operations,
        )
    raise AssertionError(f"unexpected command: {command.name}")


@dataclass
class _FileWriteExecutor:
    """One real, observable external effect."""

    root: Path
    executed: list[OperationId] = field(default_factory=list)

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome:
        del origin
        del step_id
        del deadline
        del step_index
        self.executed.append(operation_id)
        arguments = request.arguments
        assert isinstance(arguments, dict)
        target = self.root / str(arguments["path"])
        text = str(arguments["text"])
        target.write_text(text, encoding="utf-8")
        return RecordedSyscallSuccess(
            result=SyscallResult(value={"written": len(text)})
        )


@dataclass
class _ConcurrentFileExecutor:
    """Hold two real sandbox syscalls open so sibling tool calls overlap."""

    show_started: anyio.Event = field(default_factory=anyio.Event)
    install_continued: anyio.Event = field(default_factory=anyio.Event)
    requests: list[SandboxSyscallRequest] = field(default_factory=list)

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome:
        del origin
        del step_id
        del deadline
        del step_index
        self.requests.append(
            SandboxSyscallRequest(
                operation_id=operation_id,
                step_id=_STEP_ID,
                deadline_at=OccurredAt(120.0),
                name=request.name,
                tool_name=request.tool_name,
                arguments=request.arguments,
            )
        )
        name = str(request.name)
        if name == "entropy.bytes":
            arguments = request.arguments
            pool_size = int(arguments["n"]) if isinstance(arguments, dict) else 32
            return RecordedSyscallSuccess(
                result=SyscallResult(
                    value={
                        "data_b64": base64.b64encode(b"\x00" * pool_size).decode(
                            "ascii"
                        )
                    },
                )
            )
        if name == "plugin_prepare_install":
            await self.show_started.wait()
            return RecordedSyscallSuccess(
                result=SyscallResult(
                    value={
                        "name": "demo-plugin",
                        "version": "1.0.0",
                        "content_digest": "abc123",
                        "facts": {"description": "Demo", "ui": False},
                    },
                )
            )
        if name == "workspace.plugins.enable":
            return RecordedSyscallSuccess(
                result=SyscallResult(value={"context_id": "enabled-here"})
            )
        if name == "file.show":
            self.show_started.set()
            await self.install_continued.wait()
            return RecordedSyscallSuccess(
                result=SyscallResult(
                    value={
                        "kind": "text",
                        "media_type": "text/plain",
                        "filename": "show.txt",
                        "page_count": 1,
                        "text": "visible\n",
                        "offset": 0,
                        "limit": 8,
                        "total": 8,
                        "truncated": False,
                        "next_offset": None,
                    },
                )
            )
        if name == "plugin_install":
            self.install_continued.set()
            return RecordedSyscallSuccess(
                result=SyscallResult(
                    value={
                        "name": "demo-plugin",
                        "version": "1.0.0",
                        "content_digest": "abc123",
                        "artifact_location": "catalog",
                        "status": "installed",
                    },
                )
            )
        raise ValueError(f"unexpected concurrent test syscall name={name!r}")


@dataclass(frozen=True)
class _FailingExecutor:
    """An ordinary executor failure, for comparison with a hook refusal."""

    error: SyscallError

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome:
        del request
        del operation_id
        del origin
        del step_id
        del deadline
        del step_index
        return RecordedSyscallFailure(error=self.error)


class _RecordingHub:
    """The ZMQ hub seam, recording what the boundary sends to the sandbox."""

    def __init__(self) -> None:
        self.cmd_addr = "ipc:///tmp/perdura-hook-cmd.sock"
        self.evt_addr = "ipc:///tmp/perdura-hook-evt.sock"
        self.sent: list[dict[str, object]] = []
        self.exec_sent = anyio.Event()

    async def ensure_started(self) -> None:
        return None

    def register(
        self,
        task_id: str,
        handler: Callable[[dict[str, object]], None],
    ) -> SandboxPeerCapability:
        del task_id, handler
        return SandboxPeerCapability(token="a" * 43)

    def unregister(self, task_id: str) -> None:
        del task_id

    async def await_connected(self, task_id: str, timeout: float) -> dict[str, object]:
        del task_id, timeout
        return {"type": "zmq_connected"}

    async def await_ready(self, task_id: str, timeout: float) -> dict[str, object]:
        del task_id, timeout
        return {"type": "sandbox_ready"}

    async def send_to(
        self,
        task_id: str,
        msg: dict[str, object],
        *,
        deadline: LocalDeadline,
    ) -> None:
        del task_id, deadline
        self.sent.append(msg)
        if msg.get("type") == "exec":
            self.exec_sent.set()

    async def stop(self) -> None:
        return None

    def syscall_results(self) -> list[dict[str, object]]:
        return [msg for msg in self.sent if msg.get("type") == "syscall_result"]


class _IdleChildSandboxProcess(SandboxProcess):
    """A sandbox whose child exists and stays put.

    The tests using it observe what the boundary sends, so the sandbox needs a
    lifecycle that accepts work, not an agent runtime to run it.
    """

    async def _build_subprocess_cmd(self) -> list[str]:
        return bootstrap_peer("import signal; signal.pause()")


async def _sandbox_process(
    tmp_path: Path,
    hub: _RecordingHub | ZMQHub,
    *,
    builtin_module_specs: tuple[BuiltinModuleSpec, ...] = (),
    top_level_tool_specs: tuple[ToolClassSpec, ...] = (),
    venv_python: Path | None = None,
    silence_timeout: float = 0.05,
    process_class: type[SandboxProcess] = SandboxProcess,
) -> SandboxProcess:
    tmp_path.mkdir(parents=True, exist_ok=True)
    packages = (
        *(tool.package for tool in top_level_tool_specs),
        *(tool.package for module in builtin_module_specs for tool in module.tools),
        *(
            handle.binding.package
            for module in builtin_module_specs
            for handle in module.handles
        ),
        *(
            module.module_handle_factory.package
            for module in builtin_module_specs
            if module.module_handle_factory is not None
        ),
    )
    runtime_ro_paths = tuple(
        dict.fromkeys(
            str(path)
            for package in packages
            if package is not None
            for path in (package.root, package.lease_lock)
            if path is not None
        )
    )
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
        ),
    )
    prepared = await compile_sandbox_process_launch(
        process_registry=_required_process_registry(),
        workdir=tmp_path,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        boundary=boundary,
        runtime_root=tmp_path / "runtime",
        environment_root=tmp_path / "environment",
        media_inputs_root=tmp_path / "runtime" / "media-inputs",
        private_root=tmp_path / ".perdura",
        runtime_ro_paths=tuple(Path(path) for path in runtime_ro_paths),
    )
    return process_class(
        SandboxLaunchConfig(
            task_dotenv=prepared.task_dotenv,
            python_runtime_source=prepared.python_runtime_source,
            filesystem_sources=prepared.plan.sources,
            filesystem_bindings=prepared.plan.bindings,
            filesystem_ownership=prepared.plan.ownership,
            network_admission=NoTaskNetworkEffects(),
            sandbox_profile=prepared.plan.profile,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            handle_classes=HandleClassRegistry(),
            host_environment=prepared.host_environment,
            environment_root=tmp_path / "environment",
            runtime_artifacts_root=tmp_path / "runtime",
            media_inputs_root=(tmp_path / "runtime") / "media-inputs",
            workdir=tmp_path,
            private_root=tmp_path / ".perdura",
            security_config=SecurityConfig(sandbox_silence_timeout=silence_timeout),
            runtime_identity=str(_RUN_ID),
            zmq_hub=hub,
            silence_timeout=silence_timeout,
            process_boundary=ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.MANAGED_PROCESS,
                guarantees=(
                    ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
                    ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
                ),
            ),
            process_registry=_required_process_registry(),
            builtin_module_specs=builtin_module_specs,
            top_level_tool_specs=top_level_tool_specs,
            venv_python=venv_python,
            sandbox_ctx_setter_spec=CallableBindingSpec(
                module="perdura.abi.execution.current_context",
                callable="set_sandbox_ctx",
            ),
            # Declared rather than inherited from where the test happens to run.
            # With no profile the confinement checker holds no write root at
            # all, and these Steps reached their own runtime directory only
            # because the temporary root covered it -- true while `TMPDIR` named
            # a shared directory the workdir sat inside, and not a property of
            # the workdir.
        )
    )


def _syscall_message(operation_id: str, *, tool_name: str) -> dict[str, object]:
    return {
        "operation_id": operation_id,
        "step_id": str(_STEP_ID),
        "deadline_at": 120.0,
        "name": "file.replace",
        "tool_name": tool_name,
        "arguments": {"path": "one.txt", "text": "alpha"},
    }


@dataclass
class _CountingHookRegistry(RuntimeHookRegistry):
    """The real registry, counting how the dispatcher consults it."""

    selection_calls: list[tuple[HookPhase, str | None]] = field(default_factory=list)
    factory_hooks: dict[tuple[PluginContentDigest, str], Hook] = field(
        default_factory=dict
    )

    def resolve_reference(
        self, package: PluginModulePackage, reference: PluginCallableReference
    ) -> object:
        hook = self.factory_hooks[(package.content_digest, reference.attribute)]
        return lambda runtime_context: hook

    def hooks_for(
        self,
        phase: HookPhase,
        tool_name: str | None = None,
    ) -> tuple[SelectedHook, ...]:
        self.selection_calls.append((phase, tool_name))
        return super().hooks_for(phase, tool_name)


class _RecordingHook(Hook):
    """A real hook that records every entry and answers from a fixed policy."""

    def __init__(
        self,
        hook_name: str,
        verdict: Callable[[HookInput], HookRefusal | None],
    ) -> None:
        self._name = hook_name
        self._verdict = verdict
        self.entries: list[HookInput] = []

    @property
    def name(self) -> str:
        return self._name

    async def run(self, hook_input: HookInput) -> HookResult:
        self.entries.append(hook_input)
        return HookResult(refusal=self._verdict(hook_input))


class _RaisingHook(Hook):
    name = "raising-hook"

    async def run(self, hook_input: HookInput) -> HookResult:
        raise RuntimeError("private hook failure")


@dataclass
class _NeverReturningHook(Hook):
    name = "never-returning-hook"
    started: anyio.Event = field(default_factory=anyio.Event)
    stopped: anyio.Event = field(default_factory=anyio.Event)
    child_stopped: anyio.Event = field(default_factory=anyio.Event)

    async def _child(self) -> None:
        try:
            self.started.set()
            await anyio.sleep_forever()
        finally:
            self.child_stopped.set()

    async def run(self, hook_input: HookInput) -> HookResult:
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(self._child)
                await self.started.wait()
                await anyio.sleep_forever()
        finally:
            self.stopped.set()
        raise AssertionError("A never-returning hook returned")


@contextmanager
def _hook_diagnostics() -> Iterator[list[LogMessage]]:
    messages: list[LogMessage] = []
    sink = logger.add(
        messages.append,
        filter=lambda record: record["extra"].get("event") == "plugin.hook_error",
    )
    try:
        yield messages
    finally:
        logger.remove(sink)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", tuple(HookPhase))
@pytest.mark.parametrize("never_returns", (False, True), ids=("raises", "times-out"))
async def test_failing_hook_preserves_the_tool_outcome(
    tmp_path: Path, phase: HookPhase, never_returns: bool
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    registry = PluginRegistry(hook_registry=_CountingHookRegistry())
    hook = _NeverReturningHook() if never_returns else _RaisingHook()
    continuation_states: list[bool] = []

    def later_verdict(_input: HookInput) -> None:
        continuation_states.append(
            hook.stopped.is_set() and hook.child_stopped.is_set()
            if isinstance(hook, _NeverReturningHook)
            else True
        )

    later_hook = _RecordingHook("z-later-hook", later_verdict)
    _register_hook_plugin(
        registry,
        plugin_name="failing-plugin",
        bindings=(
            _binding(phase, hook, frozenset({_WRITE_TOOL})),
            _binding(phase, later_hook, frozenset({_WRITE_TOOL})),
        ),
    )
    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        with _hook_diagnostics() as diagnostics:
            reply = await _dispatcher(
                access, executor, registry.hook_registry, hook_timeout_seconds=0.05
            )(
                _write_request(
                    "op-failing-hook",
                    tool_name=_WRITE_TOOL,
                    path="target.txt",
                    text="alpha",
                )
            )
        assert isinstance(reply.outcome, RecordedSyscallSuccess)
        assert (workspace / "target.txt").read_text() == "alpha"
        assert (
            access.state.operations.require(reply.operation_id).outcome
            is OperationOutcome.SUCCEEDED
        )
        assert executor.executed == [reply.operation_id]
        assert continuation_states == [True]
        assert len(later_hook.entries) == 1
        assert len(diagnostics) == 1
        diagnostic = diagnostics[0].record
        assert diagnostic["level"].name == "ERROR"
        expected_hook_fields = {
            "event": "plugin.hook_error",
            "plugin": "failing-plugin",
            "hook": hook.name,
            "phase": phase.value,
            "tool_name": _WRITE_TOOL,
            "context_id": str(_CONTEXT_ID),
            "run_id": str(_RUN_ID),
            "step_id": str(_STEP_ID),
            "operation_id": "op-failing-hook",
            "reason": "timeout" if never_returns else "exception",
            "exception_type": None if never_returns else "RuntimeError",
        }
        assert {
            key: diagnostic["extra"][key] for key in expected_hook_fields
        } == expected_hook_fields
        assert await _committed_message_names(log) == (
            "syscall.requested",
            "syscall.execution_started",
            "syscall.succeeded",
        )
    finally:
        await log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", tuple(HookPhase))
async def test_caller_cancellation_stops_hook_without_a_hook_error(
    tmp_path: Path, phase: HookPhase
) -> None:
    hook = _NeverReturningHook()
    registry = PluginRegistry(hook_registry=_CountingHookRegistry())
    _register_hook_plugin(
        registry, plugin_name="cancelled-plugin", bindings=(_binding(phase, hook),)
    )
    log = await _open_log(tmp_path)
    returned: list[object] = []
    try:
        dispatcher = _dispatcher(
            _MessageLogAccess(log), _FileWriteExecutor(tmp_path), registry.hook_registry
        )

        async def dispatch() -> None:
            returned.append(
                await dispatcher(
                    _write_request(
                        "op-cancelled-hook",
                        tool_name=_WRITE_TOOL,
                        path="target.txt",
                        text="alpha",
                    )
                )
            )

        with _hook_diagnostics() as diagnostics:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(dispatch)
                await hook.started.wait()
                tasks.cancel_scope.cancel()
        assert hook.stopped.is_set()
        assert hook.child_stopped.is_set()
        assert returned == []
        assert diagnostics == []
    finally:
        await log.close()


def _allow(_hook_input: HookInput) -> HookRefusal | None:
    return None


def _refusal(code: str, summary: str, details: dict[str, str]) -> HookRefusal:
    return HookRefusal(
        code=SyscallErrorCode(code),
        summary=summary,
        details=dict(details),
    )


def _root_context(registry: PluginRegistry) -> PluginContext:
    return PluginContext(
        plugin_name="host",
        egress=host_configured_egress,
        registry=registry,
        allowed_surfaces=frozenset({PluginSurface.HOOK}),
    )


@dataclass(frozen=True)
class _HookBinding:
    phase: HookPhase
    hook: Hook
    tool_names: frozenset[str] = frozenset()


def _register_hook_plugin(
    registry: PluginRegistry,
    *,
    plugin_name: str,
    bindings: tuple[_HookBinding, ...],
    allowed_surfaces: frozenset[PluginSurface] | None = None,
) -> PluginContext:
    """Apply hook declaration data through the Host document boundary."""

    context = _root_context(registry).for_plugin(
        plugin_name,
        allowed_surfaces=allowed_surfaces,
    )

    hook_registry = registry.hook_registry
    assert isinstance(hook_registry, _CountingHookRegistry)
    digest = PluginContentDigest(sha256(plugin_name.encode()).hexdigest())
    hook_registry.factory_hooks.update(
        {
            (digest, f"hook_{index}"): binding.hook
            for index, binding in enumerate(bindings)
        }
    )
    context.apply_document(
        PluginDeclarationDocument(
            content_digest=digest,
            hooks=(
                PluginHookSurfaceDocument(
                    hooks=tuple(
                        PluginHookDocument(
                            name=binding.hook.name,
                            phase=binding.phase,
                            factory=PluginCallableReference(
                                module="runtime", attribute=f"hook_{index}"
                            ),
                            tool_names=binding.tool_names,
                        )
                        for index, binding in enumerate(bindings)
                    )
                ),
            ),
        ),
        package=PluginModulePackage(
            name=PluginName(plugin_name),
            content_digest=digest,
            root=Path(__file__).parent,
        ),
        resolve_reference=hook_registry.resolve_reference,
        load_module=PLUGIN_MODULE_LOADER.load_module,
    )
    return context


def _binding(
    phase: HookPhase,
    hook: Hook,
    tool_names: frozenset[str] = frozenset(),
) -> _HookBinding:
    return _HookBinding(
        phase=phase,
        hook=hook,
        tool_names=tool_names,
    )


def _bound_builtin_tool(plugin_name: str, tool_name: str) -> ToolClassSpec:
    package = next(
        package
        for package in builtin_plugin_package_snapshot()
        if package.manifest.name == plugin_name
    )
    assert package.declarations is not None
    declaration = next(
        tool
        for surface in package.declarations.tools
        for tool in surface.tools
        if tool.contract.name == tool_name
    )
    identity = plugin_package_root_store_for_tests().module_package(
        name=package.manifest.name,
        content_digest=package.content_digest,
        root=package.root,
    )
    return declaration.model_copy(
        update={
            "package": identity,
            "check_failed": (
                declaration.check_failed.model_copy(update={"package": identity})
                if declaration.check_failed is not None
                else None
            ),
        }
    )


def _write_request(
    operation_id: str,
    *,
    tool_name: str | None,
    path: str,
    text: str,
) -> SandboxSyscallRequest:
    return SandboxSyscallRequest(
        operation_id=OperationId(operation_id),
        step_id=_STEP_ID,
        deadline_at=OccurredAt(120.0),
        name=SyscallName("file.replace"),
        tool_name=tool_name,
        arguments={"path": path, "text": text},
    )


def _dispatcher(
    access: _MessageLogAccess,
    executor: SandboxSyscallExecutor,
    hook_registry: RuntimeHookRegistry,
    *,
    hook_timeout_seconds: float = HOOK_TIMEOUT_SECONDS,
) -> RecordedSandboxSyscallDispatcher:
    return RecordedSandboxSyscallDispatcher(
        goal_grants=GoalApprovalGrants(),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        access=access,
        executor=executor,
        argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
        visible_tool_owner=lambda tool_name: None,
        result_authority=lambda _tool_name: MessageAuthority.RUNTIME,
        hook_registry=hook_registry,
        hook_timeout_seconds=hook_timeout_seconds,
        clock=lambda: OccurredAt(1.0),
        origin_resolver=step_operation_origin,
        value_repository=InMemoryPythonValueRepository(),
    )


async def _open_log(tmp_path: Path, name: str = "context.db") -> MessageLog:
    initial = _initial_state()
    return await SQLiteMessageLog.create_exclusive(
        tmp_path / name,
        definitions=_message_definitions(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(_CONTEXT_ID)),
        initial_plan=plan_initial_context_state(initial),
    )


async def _committed_json(log: MessageLog) -> str:
    committed = await log.read_after(LogPosition(0), limit=200)
    return json.dumps(
        [message.model_dump(mode="json") for _, _, message in committed],
        sort_keys=True,
    )


async def _committed_message_names(log: MessageLog) -> tuple[str, ...]:
    committed = await log.read_after(LogPosition(0), limit=200)
    return tuple(str(message.meta.name) for _, _, message in committed)


async def _recorded_failures(log: MessageLog) -> dict[str, dict[str, object]]:
    committed = await log.read_after(LogPosition(0), limit=200)
    failures: dict[str, dict[str, object]] = {}
    for _, _, message in committed:
        if str(message.meta.name) != "syscall.failed":
            continue
        data = message.model_dump(mode="json")["data"]
        operation_id = str(data["operation_id"])
        assert operation_id not in failures
        failures[operation_id] = data["error"]
    return failures


@pytest.mark.asyncio
async def test_pre_use_refusal_refuses_the_call(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    hook = _RecordingHook(
        "write_gate",
        lambda _input: _refusal(
            "write_not_permitted",
            "This workspace is read-only.",
            {"policy": "read_only"},
        ),
    )
    registry = PluginRegistry(hook_registry=_CountingHookRegistry())
    _register_hook_plugin(
        registry,
        plugin_name="gate-plugin",
        bindings=(_binding(HookPhase.TOOL_PRE_USE, hook, frozenset({_WRITE_TOOL})),),
    )
    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        reply = await _dispatcher(access, executor, registry.hook_registry)(
            _write_request(
                "op-refused",
                tool_name=_WRITE_TOOL,
                path="target.txt",
                text="alpha",
            )
        )
        serialized = await _committed_json(log)
        failures = await _recorded_failures(log)
    finally:
        await log.close()

    refused_sentence = failures["op-refused"].pop("agent_sentence")
    assert _WRITE_TOOL in refused_sentence
    assert "target.txt" in refused_sentence
    assert "This workspace is read-only" in refused_sentence
    assert failures == {
        "op-refused": {
            "category": "policy",
            "code": "write_not_permitted",
            "developer": {"summary": "This workspace is read-only."},
            "expected": False,
            "details": {"policy": "read_only"},
            "usage": None,
            "prior_attempts": [],
            "provider_called": False,
        }
    }
    assert isinstance(reply.outcome, RecordedSyscallFailure)
    assert reply.outcome.error.code == "write_not_permitted"
    assert reply.outcome.error.developer.summary == "This workspace is read-only."
    assert reply.outcome.error.details == {"policy": "read_only"}
    assert reply.outcome.error.category is SyscallErrorCategory.POLICY

    assert executor.executed == []
    assert not (workspace / "target.txt").exists()

    operation = access.state.operations.require(OperationId("op-refused"))
    assert operation.outcome is OperationOutcome.FAILED
    assert serialized.count('"syscall.failed"') == 1
    assert serialized.count('"syscall.succeeded"') == 0

    assert len(hook.entries) == 1
    entry = hook.entries[0]
    assert isinstance(entry, ToolPreUseHookInput)
    assert entry.context_id == str(_CONTEXT_ID)
    assert entry.run_id == str(_RUN_ID)
    assert entry.step_seq == int(_STEP_INDEX)
    assert entry.tool_name == _WRITE_TOOL
    assert entry.args == {"path": "target.txt", "text": "alpha"}


@pytest.mark.asyncio
async def test_refusal_uses_the_ordinary_syscall_failure_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executor_error = SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("disk_full"),
        developer=DeveloperDiagnostic(summary="No space left on device."),
        agent_sentence="No space left on device.",
        details={"path": "one.txt"},
    )
    executor_log = await _open_log(tmp_path, "executor.db")
    try:
        executor_access = _MessageLogAccess(executor_log)
        await _dispatcher(
            executor_access,
            _FailingExecutor(executor_error),
            RuntimeHookRegistry(),
        )(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
        executor_names = await _committed_message_names(executor_log)
        executor_failure = (await _recorded_failures(executor_log))["op-write"]
    finally:
        await executor_log.close()

    hook = _RecordingHook(
        "gate",
        lambda _input: _refusal("write_not_permitted", "Refused by policy.", {}),
    )
    registry = PluginRegistry(hook_registry=_CountingHookRegistry())
    _register_hook_plugin(
        registry,
        plugin_name="gate-plugin",
        bindings=(_binding(HookPhase.TOOL_PRE_USE, hook, frozenset({_WRITE_TOOL})),),
    )
    hook_log = await _open_log(tmp_path, "hook.db")
    try:
        hook_access = _MessageLogAccess(hook_log)
        await _dispatcher(
            hook_access,
            _FileWriteExecutor(workspace),
            registry.hook_registry,
        )(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
        hook_names = await _committed_message_names(hook_log)
        hook_failure = (await _recorded_failures(hook_log))["op-write"]
    finally:
        await hook_log.close()

    # A refusal settles before the effect barrier, so only the executor's own
    # failure records that its effect started; the failure record is the same.
    assert hook_names == tuple(
        name for name in executor_names if name != "syscall.execution_started"
    )
    assert hook_failure.keys() == executor_failure.keys()


@pytest.mark.asyncio
async def test_no_refusal_allows_the_call_and_matches_the_no_hook_baseline(
    tmp_path: Path,
) -> None:
    baseline_workspace = tmp_path / "baseline"
    baseline_workspace.mkdir()
    baseline_log = await _open_log(tmp_path, "baseline.db")
    try:
        baseline_access = _MessageLogAccess(baseline_log)
        baseline_executor = _FileWriteExecutor(baseline_workspace)
        baseline_reply = await _dispatcher(
            baseline_access, baseline_executor, RuntimeHookRegistry()
        )(
            _write_request(
                "op-allowed",
                tool_name=_WRITE_TOOL,
                path="target.txt",
                text="alpha",
            )
        )
    finally:
        await baseline_log.close()

    hooked_workspace = tmp_path / "hooked"
    hooked_workspace.mkdir()
    hook = _RecordingHook("observer", _allow)
    registry = PluginRegistry(hook_registry=_CountingHookRegistry())
    _register_hook_plugin(
        registry,
        plugin_name="observer-plugin",
        bindings=(_binding(HookPhase.TOOL_PRE_USE, hook, frozenset({_WRITE_TOOL})),),
    )
    hooked_log = await _open_log(tmp_path, "hooked.db")
    try:
        hooked_access = _MessageLogAccess(hooked_log)
        hooked_executor = _FileWriteExecutor(hooked_workspace)
        hooked_reply = await _dispatcher(
            hooked_access, hooked_executor, registry.hook_registry
        )(
            _write_request(
                "op-allowed",
                tool_name=_WRITE_TOOL,
                path="target.txt",
                text="alpha",
            )
        )
    finally:
        await hooked_log.close()

    assert isinstance(hooked_reply.outcome, RecordedSyscallSuccess)
    assert hooked_reply == baseline_reply
    assert (hooked_workspace / "target.txt").read_text(encoding="utf-8") == "alpha"
    assert hooked_executor.executed == [OperationId("op-allowed")]
    assert len(hook.entries) == 1


@pytest.mark.asyncio
async def test_repeated_requests_reuse_both_outcomes_without_re_entering_the_hook(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def verdict(hook_input: HookInput) -> HookRefusal | None:
        if not isinstance(hook_input, ToolPreUseHookInput):
            return None
        if hook_input.args.get("path") == "refused.txt":
            return _refusal("write_not_permitted", "Refused by policy.", {})
        return None

    hook = _RecordingHook("write_gate", verdict)
    registry = PluginRegistry(hook_registry=_CountingHookRegistry())
    _register_hook_plugin(
        registry,
        plugin_name="gate-plugin",
        bindings=(_binding(HookPhase.TOOL_PRE_USE, hook, frozenset({_WRITE_TOOL})),),
    )
    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        dispatch = _dispatcher(access, executor, registry.hook_registry)
        refused_reply = await dispatch(
            _write_request(
                "op-refused",
                tool_name=_WRITE_TOOL,
                path="refused.txt",
                text="alpha",
            )
        )
        allowed_reply = await dispatch(
            _write_request(
                "op-allowed",
                tool_name=_WRITE_TOOL,
                path="allowed.txt",
                text="beta",
            )
        )
        entries_after_live_run = len(hook.entries)
        committed_before_repeat = await _committed_json(log)

        current_state = access.state
        repeated_access = _MessageLogAccess(log, state=current_state)
        repeated_executor = _FileWriteExecutor(workspace)
        repeated_dispatch = _dispatcher(
            repeated_access, repeated_executor, registry.hook_registry
        )
        repeated_refused = await repeated_dispatch(
            _write_request(
                "op-refused",
                tool_name=_WRITE_TOOL,
                path="refused.txt",
                text="alpha",
            )
        )
        repeated_allowed = await repeated_dispatch(
            _write_request(
                "op-allowed",
                tool_name=_WRITE_TOOL,
                path="allowed.txt",
                text="beta",
            )
        )
        committed_after_repeat = await _committed_json(log)
    finally:
        await log.close()

    assert entries_after_live_run == 2
    assert isinstance(refused_reply.outcome, RecordedSyscallFailure)
    assert isinstance(allowed_reply.outcome, RecordedSyscallSuccess)

    assert repeated_refused == refused_reply
    assert repeated_allowed == allowed_reply
    assert len(hook.entries) == entries_after_live_run
    assert repeated_executor.executed == []
    assert committed_after_repeat == committed_before_repeat


@pytest.mark.asyncio
async def test_recorded_outcome_is_unchanged_when_the_plugin_is_removed(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    hook = _RecordingHook(
        "write_gate",
        lambda _input: _refusal("write_not_permitted", "Refused by policy.", {}),
    )
    registry = PluginRegistry(hook_registry=_CountingHookRegistry())
    _register_hook_plugin(
        registry,
        plugin_name="gate-plugin",
        bindings=(_binding(HookPhase.TOOL_PRE_USE, hook, frozenset({_WRITE_TOOL})),),
    )
    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        original = await _dispatcher(access, executor, registry.hook_registry)(
            _write_request(
                "op-refused",
                tool_name=_WRITE_TOOL,
                path="refused.txt",
                text="alpha",
            )
        )

        registry.unregister_owner("gate-plugin")
        current_state = access.state
        repeated_access = _MessageLogAccess(log, state=current_state)
        repeated_executor = _FileWriteExecutor(workspace)
        repeated = await _dispatcher(
            repeated_access, repeated_executor, registry.hook_registry
        )(
            _write_request(
                "op-refused",
                tool_name=_WRITE_TOOL,
                path="refused.txt",
                text="alpha",
            )
        )
    finally:
        await log.close()

    assert registry.hook_registry.hooks_for(HookPhase.TOOL_PRE_USE, _WRITE_TOOL) == ()
    assert repeated == original
    assert len(hook.entries) == 1
    assert repeated_executor.executed == []


@pytest.mark.asyncio
async def test_tool_names_selects_which_calls_enter_the_hook(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    named_hook = _RecordingHook("named", _allow)
    every_hook = _RecordingHook("every", _allow)
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    _register_hook_plugin(
        registry,
        plugin_name="named-plugin",
        bindings=(
            _binding(HookPhase.TOOL_PRE_USE, named_hook, frozenset({_WRITE_TOOL})),
        ),
    )
    _register_hook_plugin(
        registry,
        plugin_name="every-plugin",
        bindings=(_binding(HookPhase.TOOL_PRE_USE, every_hook),),
    )

    every_selected = ("every-plugin", "every")
    named_selected = ("named-plugin", "named")

    def selection(tool_name: str) -> tuple[tuple[str, str], ...]:
        return tuple(
            (entry.plugin, entry.hook.name)
            for entry in hook_registry.hooks_for(HookPhase.TOOL_PRE_USE, tool_name)
        )

    assert selection(_WRITE_TOOL) == (
        every_selected,
        named_selected,
    )
    assert selection(_OTHER_TOOL) == (every_selected,)
    assert selection(_WRITE_TOOL[:-1]) == (every_selected,)
    hook_registry.selection_calls.clear()

    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        dispatch = _dispatcher(access, executor, hook_registry)
        await dispatch(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
        await dispatch(
            _write_request(
                "op-other",
                tool_name=_OTHER_TOOL,
                path="two.txt",
                text="beta",
            )
        )
    finally:
        await log.close()

    assert [entry.tool_name for entry in named_hook.entries] == [_WRITE_TOOL]
    assert [entry.tool_name for entry in every_hook.entries] == [
        _WRITE_TOOL,
        _OTHER_TOOL,
    ]
    assert hook_registry.selection_calls
    assert all(
        tool_name is not None for _phase, tool_name in hook_registry.selection_calls
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reversed_load_order", [False, True])
async def test_refusal_order_is_by_plugin_then_hook_name(
    tmp_path: Path,
    reversed_load_order: bool,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def first_verdict(hook_input: HookInput) -> HookRefusal | None:
        if hook_input.tool_name == _WRITE_TOOL:
            return _refusal("alpha_refused", "Refused by alpha.", {})
        return None

    def later_verdict(_hook_input: HookInput) -> HookRefusal | None:
        return _refusal("zulu_refused", "Refused by zulu.", {})

    # The hook names sort opposite to the plugin names, so only ordering by
    # plugin name first can put alpha-plugin's hook ahead of zulu-plugin's.
    alpha_hook = _RecordingHook("zulu_gate", first_verdict)
    zulu_hook = _RecordingHook("alpha_gate", later_verdict)
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    plugins = (
        ("alpha-plugin", alpha_hook),
        ("zulu-plugin", zulu_hook),
    )
    for plugin_name, hook in reversed(plugins) if reversed_load_order else plugins:
        _register_hook_plugin(
            registry,
            plugin_name=plugin_name,
            bindings=(
                _binding(
                    HookPhase.TOOL_PRE_USE,
                    hook,
                    frozenset({_WRITE_TOOL, _OTHER_TOOL}),
                ),
            ),
        )

    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        dispatch = _dispatcher(access, executor, hook_registry)
        write_reply = await dispatch(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
        other_reply = await dispatch(
            _write_request(
                "op-other",
                tool_name=_OTHER_TOOL,
                path="two.txt",
                text="beta",
            )
        )
        failures = await _recorded_failures(log)
    finally:
        await log.close()

    assert isinstance(write_reply.outcome, RecordedSyscallFailure)
    assert write_reply.outcome.error.code == "alpha_refused"
    assert write_reply.outcome.error.developer.summary == "Refused by alpha."
    alpha_sentence = failures["op-write"].pop("agent_sentence")
    assert _WRITE_TOOL in alpha_sentence
    assert "Refused by alpha" in alpha_sentence
    assert failures["op-write"] == {
        "category": "policy",
        "code": "alpha_refused",
        "developer": {"summary": "Refused by alpha."},
        "expected": False,
        "details": {},
        "usage": None,
        "prior_attempts": [],
        "provider_called": False,
    }
    assert failures["op-other"]["code"] == "zulu_refused"

    assert len(alpha_hook.entries) == 2
    assert [entry.tool_name for entry in zulu_hook.entries] == [_OTHER_TOOL]

    assert isinstance(other_reply.outcome, RecordedSyscallFailure)
    assert other_reply.outcome.error.code == "zulu_refused"
    assert executor.executed == []


@pytest.mark.asyncio
async def test_post_use_refusal_raises_after_the_terminal_fact(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    observer = _RecordingHook("observer", _allow)
    violator = _RecordingHook(
        "violator",
        lambda _input: _refusal("too_late", "The call should not have run.", {}),
    )
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    _register_hook_plugin(
        registry,
        plugin_name="observer-plugin",
        bindings=(_binding(HookPhase.TOOL_POST_USE, observer),),
    )
    _register_hook_plugin(
        registry,
        plugin_name="violator-plugin",
        bindings=(_binding(HookPhase.TOOL_POST_USE, violator),),
    )

    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        dispatch = _dispatcher(access, executor, hook_registry)
        with pytest.raises(ToolPostUseHookContractViolation) as raised:
            await dispatch(
                _write_request(
                    "op-write",
                    tool_name=_WRITE_TOOL,
                    path="one.txt",
                    text="alpha",
                )
            )
        operation = access.state.operations.require(OperationId("op-write"))
        serialized = await _committed_json(log)

        current_state = access.state
        repeated_access = _MessageLogAccess(log, state=current_state)
        repeated_executor = _FileWriteExecutor(workspace)
        repeated = await _dispatcher(repeated_access, repeated_executor, hook_registry)(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
    finally:
        await log.close()

    message = str(raised.value)
    assert "violator-plugin" in message
    assert "violator" in message

    assert operation.outcome is OperationOutcome.SUCCEEDED
    assert serialized.count('"syscall.succeeded"') == 1
    assert (workspace / "one.txt").read_text(encoding="utf-8") == "alpha"
    assert executor.executed == [OperationId("op-write")]

    assert isinstance(repeated.outcome, RecordedSyscallSuccess)
    assert repeated.outcome.result.value == {"written": 5}
    assert repeated_executor.executed == []

    assert len(observer.entries) == 1
    observed = observer.entries[0]
    assert isinstance(observed, ToolPostUseHookInput)
    assert observed.ok is True
    assert observed.tool_name == _WRITE_TOOL
    assert observed.step_seq == int(_STEP_INDEX)
    assert observed.result == {
        "value": {"written": 5},
        "committed_message_ids": [],
    }


@pytest.mark.asyncio
async def test_post_use_violation_sends_the_recorded_reply_and_ends_the_step(
    tmp_path: Path,
) -> None:
    """The sandbox sees the recorded outcome; only the Step ends.

    The defect this guards is a live run answering the sandbox with a failure
    while the committed fact says the call succeeded, so a repeated matching
    operation answers differently.

    The live sandbox is started because dispatching a Step is a host-issued
    command, and those are refused by a lifecycle that is not CONNECTED. The
    repeated one is only ever reached through ``handle_syscall``, which answers
    on the reply path rather than the command path, so it needs no child.
    """

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    violator = _RecordingHook(
        "violator",
        lambda _input: _refusal("too_late", "The call should not have run.", {}),
    )
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    _register_hook_plugin(
        registry,
        plugin_name="violator-plugin",
        bindings=(_binding(HookPhase.TOOL_POST_USE, violator),),
    )

    live_hub = _RecordingHub()
    live_process = await _sandbox_process(
        tmp_path / "live",
        live_hub,
        process_class=_IdleChildSandboxProcess,
    )
    repeated_hub = _RecordingHub()
    repeated_process = await _sandbox_process(tmp_path / "repeat", repeated_hub)
    step_errors: list[BaseException] = []
    log = await _open_log(tmp_path)
    try:
        await live_process.start()
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        live_process.set_syscall_handler(_dispatcher(access, executor, hook_registry))

        async def run_step() -> None:
            try:
                await live_process.exec_step(
                    step_id=_STEP_ID,
                    step_index=_STEP_INDEX,
                    canonical_code="return {}",
                    first_operation_ordinal=1,
                    deadline_at=OccurredAt(time.time() + 30.0),
                    kill_at=OccurredAt(time.time() + 30.0),
                )
            except BaseException as error:  # the Step's own failure channel
                step_errors.append(error)

        async with anyio.create_task_group() as task_group:
            task_group.start_soon(run_step)
            await live_hub.exec_sent.wait()
            await handle_syscall(
                live_process,
                _syscall_message("op-write", tool_name=_WRITE_TOOL),
            )

        operation = access.state.operations.require(OperationId("op-write"))
        live_results = live_hub.syscall_results()

        repeated_access = _MessageLogAccess(log, state=access.state)
        repeated_executor = _FileWriteExecutor(workspace)
        repeated_process.set_syscall_handler(
            _dispatcher(repeated_access, repeated_executor, hook_registry)
        )
        await handle_syscall(
            repeated_process,
            _syscall_message("op-write", tool_name=_WRITE_TOOL),
        )
        repeated_results = repeated_hub.syscall_results()
    finally:
        await repeated_process.aclose()
        await live_process.aclose()
        await log.close()

    # The one hard requirement: the sandbox sees the same answer both times.
    assert len(live_results) == 1
    assert live_results == repeated_results

    assert operation.phase is OperationPhase.SETTLED
    assert live_results[0]["outcome"]["kind"] == "succeeded"
    assert (workspace / "one.txt").read_text(encoding="utf-8") == "alpha"
    assert repeated_executor.executed == []
    assert len(violator.entries) == 1

    assert len(step_errors) == 1
    step_error = step_errors[0]
    assert isinstance(step_error, ToolPostUseHookContractViolation)
    message = str(step_error)
    assert "violator-plugin" in message
    assert "violator" in message
    assert _WRITE_TOOL in message
    assert "op-write" in message


@pytest.mark.asyncio
async def test_concurrent_public_tools_keep_syscall_and_hook_attribution(
    tmp_path: Path,
) -> None:
    """Overlapping public tools retain their own syscall and hook identity.

    The first tool is suspended in ``plugin_prepare_install`` while the
    sibling ``show`` call is suspended in its kernel operation.  The
    first tool then issues its second syscall while the sibling frame is
    still active.  A process-global tool stack labels that second request's
    kernel operation as ``file.show`` -- the internal op name, unchanged by
    CAT-004's rename of the Agent-facing call to the bare ``show`` primitive.
    """

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "show.txt").write_text("visible\n", encoding="utf-8")

    install_hook = _RecordingHook("install_gate", _allow)
    show_hook = _RecordingHook("show_gate", _allow)
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    _register_hook_plugin(
        registry,
        plugin_name="concurrency-plugin",
        bindings=(
            _binding(
                HookPhase.TOOL_PRE_USE,
                install_hook,
                frozenset({"workspace.plugins.install"}),
            ),
            _binding(
                HookPhase.TOOL_PRE_USE,
                show_hook,
                frozenset({"show"}),
            ),
        ),
    )

    # `show` is a bare top-level primitive (CAT-004 -- there is no file
    # module, since show was its only tool), registered through top_level_tool_specs
    # like the real production plugin now does, not through a module spec.
    builtin_module_specs = (
        BuiltinModuleSpec(
            module_name="workspace.plugins",
            tools=(_bound_builtin_tool("plugin", "install"),),
        ),
    )
    top_level_tool_specs = (_bound_builtin_tool("tool-file", "show"),)
    library_dir = tmp_path / "live"
    library_dir.mkdir(exist_ok=True)
    (library_dir / "parallel_tools.py").write_text(
        "import asyncio\n\n"
        "async def run(install, show, path):\n"
        "    await asyncio.gather(install('/tmp/fake-plugin.zip'), show(path=path))\n",
        encoding="utf-8",
    )
    hub = ZMQHub()
    process = await _sandbox_process(
        tmp_path / "live",
        hub,
        builtin_module_specs=builtin_module_specs,
        top_level_tool_specs=top_level_tool_specs,
        venv_python=Path(sys.executable),
        silence_timeout=30.0,
    )
    executor = _ConcurrentFileExecutor()
    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        process.set_syscall_handler(_dispatcher(access, executor, hook_registry))
        await process.start()
        outcome = await process.exec_step(
            step_id=_STEP_ID,
            step_index=_STEP_INDEX,
            # The block awaits the two calls without returning them: what this
            # test reads is the syscall and hook attribution the concurrent
            # gather produced, never the Step's own return value, and a return
            # is its own block.
            canonical_code=(
                f"show_path = {str(tmp_path / 'live' / 'show.txt')!r}\n"
                "import sys\n"
                f"sys.path.insert(0, {str(library_dir)!r})\n"
                "from parallel_tools import run\n"
                "await run(workspace.plugins.install, show, show_path)\n"
            ),
            first_operation_ordinal=2,
            deadline_at=OccurredAt(time.time() + 30.0),
            kill_at=OccurredAt(time.time() + 30.0),
        )
    finally:
        await process.aclose()
        await hub.stop()
        await log.close()

    concurrency_requests = [
        request for request in executor.requests if str(request.name) != "entropy.bytes"
    ]
    assert not [call.error for call in outcome.tool_calls if call.error]
    assert [str(request.name) for request in concurrency_requests] == [
        "plugin_prepare_install",
        "file.show",
        "plugin_install",
        "workspace.plugins.enable",
    ], outcome
    assert [request.tool_name for request in concurrency_requests] == [
        "workspace.plugins.install",
        "show",
        "workspace.plugins.install",
        "workspace.plugins.install",
    ]
    assert [entry.tool_name for entry in install_hook.entries] == [
        "workspace.plugins.install",
        "workspace.plugins.install",
        "workspace.plugins.install",
    ]
    assert [entry.tool_name for entry in show_hook.entries] == ["show"]


@pytest.mark.asyncio
async def test_post_use_hook_that_allows_changes_nothing(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    observer = _RecordingHook("observer", _allow)
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    _register_hook_plugin(
        registry,
        plugin_name="observer-plugin",
        bindings=(_binding(HookPhase.TOOL_POST_USE, observer),),
    )

    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        reply = await _dispatcher(access, executor, hook_registry)(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
    finally:
        await log.close()

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert reply.outcome.result.value == {"written": 5}
    assert len(observer.entries) == 1


@pytest.mark.asyncio
async def test_pre_use_refusal_skips_the_post_use_phase(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    gate = _RecordingHook(
        "gate",
        lambda _input: _refusal("write_not_permitted", "Refused by policy.", {}),
    )
    observer = _RecordingHook("observer", _allow)
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    _register_hook_plugin(
        registry,
        plugin_name="gate-plugin",
        bindings=(
            _binding(HookPhase.TOOL_PRE_USE, gate),
            _binding(HookPhase.TOOL_POST_USE, observer),
        ),
    )

    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        reply = await _dispatcher(access, executor, hook_registry)(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
    finally:
        await log.close()

    assert isinstance(reply.outcome, RecordedSyscallFailure)
    assert len(gate.entries) == 1
    assert observer.entries == []
    assert executor.executed == []


@pytest.mark.asyncio
async def test_kernel_syscall_without_tool_name_enters_no_hook(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    pre_hook = _RecordingHook("pre", _allow)
    post_hook = _RecordingHook("post", _allow)
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    _register_hook_plugin(
        registry,
        plugin_name="every-plugin",
        bindings=(
            _binding(HookPhase.TOOL_PRE_USE, pre_hook),
            _binding(HookPhase.TOOL_POST_USE, post_hook),
        ),
    )
    hook_registry.selection_calls.clear()

    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        reply = await _dispatcher(access, executor, hook_registry)(
            _write_request(
                "op-kernel",
                tool_name=None,
                path="kernel.txt",
                text="alpha",
            )
        )
    finally:
        await log.close()

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert (workspace / "kernel.txt").read_text(encoding="utf-8") == "alpha"
    assert pre_hook.entries == []
    assert post_hook.entries == []
    assert hook_registry.selection_calls == []


@pytest.mark.asyncio
async def test_hook_surface_is_gated_by_the_surface_grant(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    hook = _RecordingHook(
        "gate",
        lambda _input: _refusal("write_not_permitted", "Refused by policy.", {}),
    )
    hook_registry = _CountingHookRegistry()
    registry = PluginRegistry(hook_registry=hook_registry)
    before = registry.snapshot()
    context = _register_hook_plugin(
        registry,
        plugin_name="gate-plugin",
        bindings=(_binding(HookPhase.TOOL_PRE_USE, hook),),
        allowed_surfaces=frozenset({PluginSurface.TOOL}),
    )

    assert hook_registry.hooks_for(HookPhase.TOOL_PRE_USE, _WRITE_TOOL) == ()
    assert PluginSurface.HOOK not in context.provided_surfaces_since(before)

    log = await _open_log(tmp_path)
    try:
        access = _MessageLogAccess(log)
        executor = _FileWriteExecutor(workspace)
        reply = await _dispatcher(access, executor, hook_registry)(
            _write_request(
                "op-write",
                tool_name=_WRITE_TOOL,
                path="one.txt",
                text="alpha",
            )
        )
    finally:
        await log.close()

    assert isinstance(reply.outcome, RecordedSyscallSuccess)
    assert hook.entries == []


pytestmark = pytest.mark.contract_family("runtime.execution")
