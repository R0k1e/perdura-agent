"""Durable native Handle identity, restart, close, readiness and result behavior."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import cloudpickle
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import register_standard_plugins
from helpers.compound_context_facts import observations
from helpers.context_definitions import context_commands
from helpers.long_context_history import long_context
from helpers.native_creation_scenario import native_creation_scenario
from helpers.native_handle_result import bind_handle_runtime
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.prepared_shell_context import (
    recorded_shell_context,
    shell_context_resources,
)
from helpers.python_values import python_value_ref
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.shell_runtime import default_shell_runtime_services
from perdura.abi.execution.context import FilesystemDirectoryPort, StepKernelCtx
from perdura.abi.execution.current_context import set_sandbox_ctx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.network import TaskSessionControlledEgressRoute
from perdura.abi.execution.process_boundary import (
    ResolvedProcessBoundary,
)
from perdura.abi.execution.run_owned_operations import (
    OperationOperation,
    RunOwnedOperationPort,
)
from perdura.abi.execution.sandbox import (
    SandboxBoundaryValue,
    SandboxProfile,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.execution.tool_invocation import set_tool_invoker
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.shell_runtime import (
    ShellCancelOutcome,
    ShellLaunchOwner,
    ShellReleaseFence,
    ShellRunningAs,
    StepShellLaunchOwner,
)
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation,
)
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.handle_ready import (
    ContextGoalIdentity,
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleReady,
    ShellInvocationIdentity,
)
from perdura.abi.tool.handle_status import ResultState, SessionState
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.abi.tool.results import KernelError, ShellOutput, ShellResult
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    HandleDisclosureTier,
    HandleMethodSpec,
    HandleProtocolKind,
    HandleSpec,
    HistoricalProtocol,
    MessageEndpointProtocol,
    ObservableProtocol,
    SessionProtocol,
    ToolGist,
)
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.recorded_operation import RecordedOperationRecovery
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.shell_runtime_ports import detect_boundary_violation
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.goal import (
    ContextGoalCreator,
    ContextGoalReturned,
    ContextGoalSignature,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.execution_identity import derive_run_runtime_identity
from perdura.kernel.messaging.command import Command
from perdura.kernel.operation.context_goal_completion import (
    plan_context_goal_completion,
)
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HandleReadyPresentation,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_REQUEST,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.messages import SYSCALL_SUCCEEDED
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.plugins.builtin.mcp.handles import MCPCallHandle
from perdura.plugins.builtin.shell.driver import (
    ShellDriver,
    ShellInvocationHandle,
    ShellSessionHandle,
)
from perdura.plugins.builtin.web.driver import WebDownloadHandle
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL
from pydantic import BaseModel, ValidationError

_OWNER_RUN = RunId("run-owner")
_UNRELATED_RUN = RunId("run-unrelated")
_OWNER_CONTEXT = ContextId("context-owner")


@pytest.fixture(autouse=True)
def _sandbox_dispatch() -> Iterator[None]:
    set_sandbox_ctx(None)
    set_tool_invoker(invoke_visible_tool_async)
    yield
    set_sandbox_ctx(None)
    set_tool_invoker(None)


@pytest.fixture(autouse=True)
def _source_resources():
    with shell_context_resources():
        yield


# ── External process edge ────────────────────────────────────────────────────


class _ExternalShellInvocation:
    def __init__(self, invocation_id: str, *, settled: bool = True) -> None:
        self._invocation_id = invocation_id
        self._completion: asyncio.Future[ShellResult] = (
            asyncio.get_event_loop().create_future()
        )
        if settled:
            self._completion.set_result(ShellResult(stdout="", stderr="", exit_code=0))

    @property
    def invocation_id(self) -> str:
        return self._invocation_id

    @property
    def completion(self) -> asyncio.Future[ShellResult]:
        return self._completion

    @property
    def running_as(self) -> ShellRunningAs | None:
        return None if self._completion.done() else ShellRunningAs.PROCESS_GROUP

    def output(self) -> ShellOutput:
        return ShellOutput(stdout="", stderr="")

    async def result(self) -> ShellResult:
        return await self._completion


class _ExternalShellSession:
    """Stand-in for the OS process a shell session owns."""

    def __init__(
        self, workdir: Path, ledger: list[str], *, settle_invocations: bool = True
    ) -> None:
        self._workdir = workdir
        self._ledger = ledger
        self._settle_invocations = settle_invocations
        self._spawned = 0

    def get_cwd(self) -> str:
        return str(self._workdir)

    def begin_network_invocation(self, operation_id: str) -> None:
        del operation_id

    def close_network_invocation(
        self, operation_id: str
    ) -> tuple[PermissionRefusal, ...]:
        del operation_id
        return ()

    async def execute(self, command: tuple[str, ...], timeout: int) -> ShellResult:
        del command, timeout
        return ShellResult(stdout="", stderr="", exit_code=0)

    async def spawn_with_env(
        self,
        command: tuple[str, ...],
        timeout: int,
        *,
        env: dict[str, str] | None = None,
        stdin_text: str | None = None,
        before_release: ShellReleaseFence | None = None,
    ) -> _ExternalShellInvocation:
        del command, timeout, env, stdin_text
        if before_release is not None:
            await before_release()
        self._spawned += 1
        return _ExternalShellInvocation(
            invocation_id=f"invocation-{self._spawned}",
            settled=self._settle_invocations,
        )

    async def cancel_invocation(self, invocation_id: str) -> ShellCancelOutcome:
        del invocation_id
        raise AssertionError("cancelling is outside these scenarios")

    async def stop(self) -> None:
        self._ledger.append("stop")


class _ExternalShellFactory:
    def __init__(self, *, settle_invocations: bool = True) -> None:
        self.settle_invocations = settle_invocations
        self.opened: list[tuple[ContextId, RunId]] = []
        self.closed: list[str] = []

    async def __call__(
        self,
        *,
        workdir: Path,
        shared_dir: Path | None,
        context_id: ContextId,
        owner: ShellLaunchOwner,
        process_boundary: ResolvedProcessBoundary,
        sandbox_profile: SandboxProfile,
        filesystem_plan: ExecutionFilesystemPlan,
        launch_directory: FilesystemDirectoryPort,
        task_dotenv: CapturedTaskDotenv,
        process_registry: object | None,
        network_egress: object | None = None,
        task_session_controlled_routes: tuple[
            TaskSessionControlledEgressRoute, ...
        ] = (),
        start_cwd: Path | None = None,
        initial_operation_id: OperationId | None = None,
    ) -> _ExternalShellSession:
        assert initial_operation_id is None
        launch_directory.require_current()
        del filesystem_plan, task_dotenv
        del shared_dir, process_boundary, sandbox_profile
        del process_registry, network_egress
        del task_session_controlled_routes, start_cwd
        assert isinstance(owner, StepShellLaunchOwner)
        self.opened.append((context_id, owner.run_id))
        return _ExternalShellSession(
            workdir, self.closed, settle_invocations=self.settle_invocations
        )


def _kernel_context(
    *,
    run_id: RunId,
    workdir: Path,
    context_id: ContextId = _OWNER_CONTEXT,
    operations: RunOwnedOperationPort | None = None,
) -> StepKernelCtx:
    return recorded_shell_context(
        workdir=workdir, context_id=context_id, run_id=run_id, operations=operations
    )


class _RecordingProcessContext(SandboxProcessContext):
    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.reports.append(report)


class _ShellSandbox(SandboxCtxBus):
    """Real sandbox bus/bookkeeping with only its syscall transport isolated."""

    def __init__(
        self,
        driver: ShellDriver,
        *,
        run_id: RunId,
        workdir: Path,
        context_id: ContextId = _OWNER_CONTEXT,
        boundary: NativeRunOperationBoundary | None = None,
    ):
        process = _RecordingProcessContext(
            patch={"max_var_value_len": 100},
            workdir=str(workdir),
            context_id=context_id,
            run_id=run_id,
            runtime_identity=derive_run_runtime_identity(context_id, run_id, 1),
        )
        process.reports = []
        step_id = (
            boundary.template.step_id if boundary is not None else StepId("shell-step")
        )
        process.begin_step_identity(
            step_id=step_id,
            step_index=StepSeq(0)
            if boundary is None
            else boundary.state.step(step_id).seq,
            first_operation_ordinal=FIRST_SANDBOX_OPERATION_ORDINAL,
        )
        super().__init__(process)
        self._operations = {
            registration.name: registration.provider for registration in driver.ops()
        }
        self.boundary = boundary
        self.calls: list[tuple[str, JsonObject]] = []
        self.last_executor: RunOwnedOperationExecutor | None = None

    async def sys_call(
        self, op: str, args: JsonObject | None = None
    ) -> SandboxBoundaryValue:
        arguments: JsonObject = dict(args or {})
        self.calls.append((op, arguments))
        executor = (
            None
            if self.boundary is None
            else self.boundary.executor(
                op, arguments, operation_id=OperationId(f"source:{len(self.calls)}")
            )
        )
        self.last_executor = executor
        if op == OperationOperation.RESULT_READ.value:
            if executor is None:
                raise AssertionError(
                    "A result read requires canonical operation records"
                )
            return await executor.operation(OperationOperation.RESULT_READ, arguments)
        assert self.run_id is not None
        context = _kernel_context(
            context_id=self.context_id,
            run_id=self.run_id,
            workdir=Path(self.workdir),
            operations=executor,
        )
        return await self._operations[op](arguments, context)


async def _open_session(
    driver: ShellDriver,
    context: StepKernelCtx,
    *,
    session_id: str = "session-owned",
) -> str:
    provider = next(
        item.provider for item in driver.ops() if item.name == "shell.new_session"
    )
    result = await provider({"connect_id": session_id}, context)
    identity = result.get("session_id") if isinstance(result, dict) else None
    if not isinstance(identity, str):
        raise AssertionError(
            "The shell provider must return its actual session identity"
        )
    return identity


def _driver(factory: _ExternalShellFactory) -> ShellDriver:
    return ShellDriver(
        [],
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=factory,
        boundary_violation_detector=detect_boundary_violation,
    )


async def _open_owned_session(
    driver: ShellDriver,
    workdir: Path,
    *,
    run_id: RunId = _OWNER_RUN,
    context_id: ContextId = _OWNER_CONTEXT,
) -> str:
    return await _open_session(
        driver,
        _kernel_context(context_id=context_id, run_id=run_id, workdir=workdir),
    )


# ── TOOL-HANDLE-001 ──────────────────────────────────────────────────────────


def test_serialization_retains_the_durable_public_handle_identity() -> None:
    handle = ShellSessionHandle(
        session_id="session-1", workdir="/work", rate=3, window=30.0
    )

    serialized = handle.serialize()

    # The session id is the identity the shell driver is asked about; workdir,
    # rate, and window are configuration the session carries, not names.
    assert serialized == {
        "type": "ShellSessionHandle",
        "_is_handle": True,
        "session_id": "session-1",
    }


def test_serialization_never_exposes_the_ephemeral_external_session() -> None:
    handle = ShellSessionHandle(session_id="session-1", workdir="/work")
    handle.mark_session_live()

    serialized = handle.serialize()
    restored = cloudpickle.loads(cloudpickle.dumps(handle))

    assert handle.session_live is True
    assert restored.session_live is False
    assert restored.serialize() == serialized


@pytest.mark.anyio
async def test_restart_reconnects_the_handle_by_its_durable_identity(
    tmp_path: Path,
) -> None:
    factory = _ExternalShellFactory()
    session_id = await _open_owned_session(_driver(factory), tmp_path)

    restarted = _driver(factory)
    reconnected = await _open_session(
        restarted,
        _kernel_context(run_id=_OWNER_RUN, workdir=tmp_path),
        session_id=session_id,
    )

    assert reconnected == session_id
    assert factory.opened == [(_OWNER_CONTEXT, _OWNER_RUN)] * 2


@pytest.mark.anyio
@pytest.mark.parametrize(
    "context_id,run_id",
    [
        (ContextId("other-context"), _UNRELATED_RUN),
        (ContextId("other-context"), _OWNER_RUN),
    ],
)
async def test_foreign_context_fails_closed_on_the_handle_identity(
    tmp_path: Path,
    context_id: ContextId,
    run_id: RunId,
) -> None:
    factory = _ExternalShellFactory()
    driver = _driver(factory)
    session_id = await _open_owned_session(driver, tmp_path)

    with pytest.raises(PermissionError):
        await _open_session(
            driver,
            _kernel_context(context_id=context_id, run_id=run_id, workdir=tmp_path),
            session_id=session_id,
        )

    assert factory.closed == []


@pytest.mark.anyio
async def test_a_later_execution_reuses_its_contexts_live_session_without_reacquiring(
    tmp_path: Path,
) -> None:
    factory = _ExternalShellFactory()
    driver = _driver(factory)
    session_id = await _open_owned_session(driver, tmp_path)

    resumed = await _open_session(
        driver,
        _kernel_context(
            context_id=_OWNER_CONTEXT, run_id=_UNRELATED_RUN, workdir=tmp_path
        ),
        session_id=session_id,
    )

    assert resumed == session_id
    assert factory.opened == [(_OWNER_CONTEXT, _OWNER_RUN)]
    assert factory.closed == []


@pytest.mark.anyio
async def test_repeated_close_is_idempotent_and_closes_the_resource_once(
    tmp_path: Path,
) -> None:
    factory = _ExternalShellFactory()
    driver = _driver(factory)
    session_id = await _open_owned_session(driver, tmp_path)
    sandbox = _ShellSandbox(driver, run_id=_OWNER_RUN, workdir=tmp_path)
    set_sandbox_ctx(sandbox)
    handle = ShellSessionHandle(session_id=session_id, workdir=str(tmp_path))
    handle.mark_session_live()

    await handle.release()
    await handle.release()

    assert [operation for operation, _ in sandbox.calls] == ["shell.close"]
    assert factory.closed == ["stop"]
    assert handle.session is SessionState.CLOSED
    assert handle.session_live is False


@pytest.mark.anyio
async def test_released_identity_cannot_restore_the_external_resource(
    tmp_path: Path,
) -> None:
    factory = _ExternalShellFactory()
    driver = _driver(factory)
    session_id = await _open_owned_session(driver, tmp_path)
    sandbox = _ShellSandbox(driver, run_id=_OWNER_RUN, workdir=tmp_path)
    set_sandbox_ctx(sandbox)
    handle = ShellSessionHandle(session_id=session_id, workdir=str(tmp_path))
    handle.mark_session_live()
    await handle.release()

    with pytest.raises(ResourceClosed):
        await _open_session(
            driver,
            _kernel_context(run_id=_OWNER_RUN, workdir=tmp_path),
            session_id=session_id,
        )


# ── TOOL-HANDLE-002 ──────────────────────────────────────────────────────────


def _registered_handle_classes() -> tuple[type[BaseHandle], ...]:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
        )
    )
    classes: list[type[BaseHandle]] = []
    for declaration in registry.iter_handle_classes():
        handle_class = registry.handle_classes.resolve(declaration.contract.handle_type)
        if not (
            isinstance(handle_class, type) and issubclass(handle_class, BaseHandle)
        ):
            raise AssertionError(
                f"the builtin plugin set registered a non-BaseHandle class: "
                f"{handle_class!r}"
            )
        classes.append(handle_class)
    if not classes:
        raise AssertionError("the builtin plugin set registered no Handle class")
    return tuple(classes)


def _methods_by_name(contract: HandleSpec) -> dict[str, HandleMethodSpec]:
    return {method.name: method for method in contract.methods}


def test_universal_state_is_supplied_only_by_the_base_handle_root() -> None:
    assert {kind.value for kind in HandleProtocolKind} == {
        "async_result",
        "cancellable",
        "observable",
        "historical",
        "message_endpoint",
        "interaction_endpoint",
        "reply_anchor",
        "session",
    }, (
        "the capability vocabulary gained or lost a member; universal state must "
        "never become a declarable capability such as ManagedJob or ManagedSession"
    )

    for handle_class in _registered_handle_classes():
        contract = handle_class.contract
        assert issubclass(handle_class, BaseHandle), (
            f"{handle_class.__name__} is not composed on the single Handle root"
        )
        assert "state" in _methods_by_name(contract), (
            f"{handle_class.__name__} lost the universal state method"
        )
        {
            method.name
            for protocol in contract.protocols
            for method in protocol.methods()
        }


def test_im_sessions_share_the_channel_endpoint_behavior() -> None:
    endpoint_only = ChannelHandle.contract
    composed = IMSessionHandle.contract

    assert {protocol.kind for protocol in endpoint_only.protocols} == {
        HandleProtocolKind.MESSAGE_ENDPOINT,
        HandleProtocolKind.INTERACTION_ENDPOINT,
    }
    assert {protocol.kind for protocol in composed.protocols} >= {
        HandleProtocolKind.MESSAGE_ENDPOINT,
        HandleProtocolKind.INTERACTION_ENDPOINT,
    }

    alone = _methods_by_name(endpoint_only)
    together = _methods_by_name(composed)
    for name in ("send", "messages"):
        assert alone[name].kernel_ops == together[name].kernel_ops
        # A Handle method is a method declaration carrying no receiver
        # (CAP-008), so the endpoint call and its result shape are now
        # byte-identical across every composing Handle -- there is no
        # per-Handle receiver left to strip before comparing them.
        assert alone[name].executor_kind is together[name].executor_kind
    # Only the channel's send takes alert, which needs a person on the channel.
    assert alone["messages"].signature == together["messages"].signature

    bare = HandleSpec(
        handle_type="BareEndpointHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Carry one endpoint and nothing else.",
        visible_prefix="example.bare_endpoint",
        resource_type="endpoint",
        identity_fields=("channel_id",),
        protocols=(
            MessageEndpointProtocol(
                send_operation="example.send",
                messages_operation="example.messages",
            ),
        ),
    )
    enriched = HandleSpec(
        handle_type="EnrichedEndpointHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Carry one endpoint next to every other capability.",
        visible_prefix="example.enriched_endpoint",
        resource_type="endpoint",
        identity_fields=("channel_id", "operation_id"),
        protocols=(
            MessageEndpointProtocol(
                send_operation="example.send",
                messages_operation="example.messages",
            ),
            AsyncResultProtocol(
                gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
            ),
            ObservableProtocol(operation="example.observe", gist=ToolGist.VALUE),
            SessionProtocol(close_operation="example.close"),
        ),
    )

    bare_methods = _methods_by_name(bare)
    enriched_methods = _methods_by_name(enriched)
    assert {name: bare_methods[name] for name in ("send", "messages")} == {
        name: enriched_methods[name] for name in ("send", "messages")
    }


def test_observation_and_history_are_never_inferred_from_async_result() -> None:
    observable = ObservableProtocol(
        operation="example.observe", gist=ToolGist.VALUE
    ).methods()
    historical = HistoricalProtocol(
        operation="example.history", gist=ToolGist.VALUE
    ).methods()
    assert tuple(method.name for method in observable) == ("observe",)
    assert tuple(method.name for method in historical) == ("history",)
    assert "limit" in historical[0].signature

    async_result_only = HandleSpec(
        handle_type="AsyncResultOnlyHandle",
        tier=HandleDisclosureTier.CHAIN,
        description="Carry one asynchronous result and nothing else.",
        visible_prefix="example.async_result_only",
        resource_type="example",
        identity_fields=("operation_id",),
        protocols=(
            AsyncResultProtocol(
                gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
            ),
        ),
    )
    assert tuple(method.name for method in async_result_only.methods) == ("state",)
    assert async_result_only.result_reader() is not None

    for handle_class in (MCPCallHandle, WebDownloadHandle):
        assert handle_class.contract.result_reader() is not None

    session_history = _methods_by_name(ShellSessionHandle.contract)
    assert "history" in session_history

    both = _methods_by_name(ShellInvocationHandle.contract)
    assert {"observe", "history"} <= both.keys()
    assert both["observe"].kernel_ops != both["history"].kernel_ops


_ASYNC_RESULT_HANDLES = (
    ShellInvocationHandle,
    MCPCallHandle,
    WebDownloadHandle,
)


@dataclass(frozen=True)
class _PendingInvocation:
    driver: ShellDriver
    handle: ShellInvocationHandle
    operations: RunOwnedOperationExecutor
    access: NativeRunOperationBoundary


async def _spawn_never_finishing_invocation(
    tmp_path: Path, *, factory=None
) -> _PendingInvocation:
    """Return the Handle of an Invocation whose external process never answers.

    The external completion future is left unresolved on purpose: a factory that
    waited for the operation would never return, so reaching the assertions at
    all is itself part of the evidence.
    """

    access = NativeRunOperationBoundary(tmp_path)
    bind_handle_runtime(access)
    driver = _driver(factory or _ExternalShellFactory(settle_invocations=False))
    owner, context_id = access.template.run_id, access.template.context_id
    session_id = await _open_session(
        driver,
        _kernel_context(context_id=context_id, run_id=owner, workdir=tmp_path),
    )
    sandbox = _ShellSandbox(
        driver, context_id=context_id, run_id=owner, workdir=tmp_path, boundary=access
    )
    set_sandbox_ctx(sandbox)
    session = ShellSessionHandle(session_id=session_id, workdir=str(tmp_path))
    session.mark_session_live()
    handle = await session.spawn(["sleep", "600"]).handle()
    if not isinstance(handle, ShellInvocationHandle) or sandbox.last_executor is None:
        raise AssertionError(
            "spawn must return a Handle backed by a recorded operation"
        )
    return _PendingInvocation(
        driver=driver, handle=handle, operations=sandbox.last_executor, access=access
    )


class _RecoveryRuntime:
    def __init__(self, boundary: NativeRunOperationBoundary):
        self.boundary = boundary

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.boundary.resident_state(context_id)

    def command_time(self) -> OccurredAt:
        return OccurredAt(10_000)

    def new_deadline(self):
        return actor_test_deadline()

    async def submit(self, context_id: ContextId, command: Command, *, deadline):
        assert context_id == self.boundary.state.record.context_id
        return await self.boundary.family.submit(command)


def _shell_identity(handle: ShellInvocationHandle) -> ShellInvocationIdentity:
    return ShellInvocationIdentity(
        invocation_id=handle.invocation_id,
        session_id=handle.session_id,
        command=list(handle.command),
    )


def _syscall_error(summary: str) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("shell_invocation_terminal"),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=summary,
        details={},
    )


def _committed_readiness(access: NativeRunOperationBoundary) -> tuple[HandleReady, ...]:
    return tuple(
        HandleReady.model_validate(message.data)
        for message in observations(access.family.messages)
        if message.meta.name == HANDLE_READY
    )


@pytest.mark.anyio
async def test_async_result_handles_commit_one_operation_before_the_factory_returns(
    tmp_path: Path,
) -> None:
    for handle_class in _ASYNC_RESULT_HANDLES:
        contract = handle_class.contract
        assert HandleProtocolKind.ASYNC_RESULT in {
            protocol.kind for protocol in contract.protocols
        }, f"{handle_class.__name__} no longer declares AsyncResult"
        assert [
            name for name in contract.identity_fields if name == "operation_id"
        ] == ["operation_id"], (
            f"{handle_class.__name__} must carry exactly one operation_id identity; "
            f"identity_fields={contract.identity_fields!r}"
        )
        assert handle_class.model_fields["operation_id"].frozen is True, (
            f"{handle_class.__name__}.operation_id must be frozen"
        )

    pending = await _spawn_never_finishing_invocation(tmp_path)

    record = pending.operations.handle_operation_record(pending.handle.operation_id)
    assert record is not None, (
        "the AsyncResult factory returned before its OperationRecord was "
        f"committed; operation_id={pending.handle.operation_id!r}"
    )
    assert record.phase is OperationPhase.EXECUTING
    assert record.request.name == SyscallName("shell.invocation")


@pytest.mark.anyio
async def test_async_result_factory_returns_a_running_handle_without_waiting(
    tmp_path: Path,
) -> None:
    pending = await _spawn_never_finishing_invocation(tmp_path)

    assert pending.handle.result_state is ResultState.PENDING
    assert not pending.handle.consumed
    record = pending.operations.handle_operation_record(pending.handle.operation_id)
    assert record is not None
    assert record.outcome is None, (
        f"the factory waited for the underlying operation to finish; record={record!r}"
    )
    assert record.terminal_at is None
    assert record.result is None


@pytest.mark.anyio
async def test_awaiting_an_async_result_reads_the_ready_record_and_types_each_outcome(
    tmp_path: Path,
) -> None:
    succeeded = await _spawn_never_finishing_invocation(tmp_path / "succeeded")
    await succeeded.operations.complete_handle_operation(
        HandleCompletionWithResult(
            operation_id=succeeded.handle.operation_id,
            identity=_shell_identity(succeeded.handle),
            operation="shell.invocation",
            status=OperationOutcome.SUCCEEDED,
            result=SyscallResult(
                value={"exit_code": 0, "stdout": "done", "stderr": ""},
            ),
        )
    )

    readiness = _committed_readiness(succeeded.access)
    assert [ready.status for ready in readiness] == [OperationOutcome.SUCCEEDED]
    assert readiness[0].operation_id == succeeded.handle.operation_id
    committed = succeeded.operations.handle_operation_record(
        succeeded.handle.operation_id
    )
    assert committed is not None
    assert committed.outcome is OperationOutcome.SUCCEEDED
    assert committed.result is not None
    result = await succeeded.handle
    assert isinstance(result, dict)
    assert {key: value for key, value in result.items() if value is not None} == (
        committed.result.value
    )
    assert succeeded.handle.result_state is ResultState.COMPLETED

    terminal_outcomes = tuple(
        outcome
        for outcome in OperationOutcome
        if outcome is not OperationOutcome.SUCCEEDED
    )
    raised_types: dict[OperationOutcome, str] = {}
    for status in terminal_outcomes:
        pending = await _spawn_never_finishing_invocation(tmp_path / status.value)
        await pending.operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=pending.handle.operation_id,
                identity=_shell_identity(pending.handle),
                operation="shell.invocation",
                status=status,
                error=_syscall_error(f"the invocation ended {status.value}"),
            )
        )

        readiness = _committed_readiness(pending.access)
        assert [ready.status for ready in readiness] == [status]
        record = pending.operations.handle_operation_record(pending.handle.operation_id)
        assert record is not None
        assert record.outcome is status

        with pytest.raises(KernelError) as raised:
            await pending.handle
        raised_types[status] = type(raised.value).__name__

    assert len(set(raised_types.values())) == len(terminal_outcomes), (
        "awaiting must report a distinct typed error for each terminal outcome so "
        "the Agent can tell an uncertain effect from a refused one; "
        f"raised={ {status.value: name for status, name in raised_types.items()}!r}"
    )


@pytest.mark.anyio
async def test_restart_settles_uncertain_operations_and_tells_the_waiting_owner(
    tmp_path: Path,
) -> None:
    pending = await _spawn_never_finishing_invocation(tmp_path)
    executing_id = pending.handle.operation_id
    never_dispatched = OperationId("handle:shell:job-1:never-dispatched")
    await pending.access.family.submit(
        Command(
            command_id=CommandId("request:never-dispatched"),
            name=RECORD_SYSCALL_REQUEST,
            data=RecordSyscallRequest(
                host_handle_source_operation_id=None,
                operation_id=never_dispatched,
                context_id=pending.operations.context_id,
                run_id=pending.operations.run_id,
                origin=pending.operations.operation_origin,
                request=SyscallRequest(
                    name=SyscallName("shell.invocation"),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments={
                        "identity": _shell_identity(pending.handle).model_dump(
                            mode="json"
                        )
                    },
                ),
                message_id=MessageId("request-never-dispatched"),
                occurred_at=OccurredAt(10.0),
                deadline_at=OccurredAt(40.0),
            ),
        ),
    )

    async def no_durable_pending_effect(state, operation):
        assert operation.context_id == state.record.context_id
        return False

    await RecordedOperationRecovery(
        _RecoveryRuntime(pending.access), no_durable_pending_effect
    ).catch_up(pending.operations.context_id)

    operations = pending.access.state.operations
    assert operations.require(never_dispatched).outcome is OperationOutcome.TIMED_OUT
    assert operations.require(executing_id).outcome is OperationOutcome.OUTCOME_UNKNOWN

    readiness = _committed_readiness(pending.access)
    assert {ready.operation_id: ready.status for ready in readiness} == {
        never_dispatched: OperationOutcome.TIMED_OUT,
        executing_id: OperationOutcome.OUTCOME_UNKNOWN,
    }, (
        "restart recovery must tell the owner about each settled operation so it "
        f"can decide whether to create a new one; readiness={readiness!r}"
    )


def test_shell_public_surface_keeps_invocation_and_session_identities() -> None:
    assert ShellInvocationHandle.contract.handle_type == "ShellInvocationHandle"
    assert "invocation_id" in ShellInvocationHandle.contract.identity_fields
    assert {"invocation_id", "session_id"} <= set(ShellInvocationIdentity.model_fields)
    operations = {
        operation
        for contract in (ShellInvocationHandle.contract, ShellSessionHandle.contract)
        for method in contract.methods
        for operation in method.kernel_ops
    }
    assert {
        "shell.spawn",
        "shell.close",
        "shell.invocation_cancel",
        "shell.invocation_observe",
        "shell.invocation_history",
        "shell.session_history",
    } <= operations


def test_malformed_readiness_payload_is_rejected() -> None:
    with pytest.raises(ValidationError):
        HandleReady.model_validate({"operation_id": "operation-1"})

    valid = HandleReady.model_validate(
        {
            "operation_id": "operation-1",
            "context_id": _OWNER_CONTEXT,
            "owner_run_id": _OWNER_RUN,
            "identity": {
                "kind": "shell_invocation",
                "invocation_id": "job-1",
                "session_id": "session-1",
                "command": ["printf", "done"],
            },
            "operation": "shell.invocation",
            "status": "succeeded",
        }
    )
    assert (valid.context_id, valid.owner_run_id) == (_OWNER_CONTEXT, _OWNER_RUN)


def test_handle_ready_projection_is_owner_fact_without_result_or_internal_identity() -> (
    None
):
    message = Message(
        meta=MessageMeta(
            id=MessageId("handle-ready-1"),
            name=HANDLE_READY,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("handle-behavior-test"),
            ),
            at=OccurredAt(5.0),
        ),
        data=HandleReady(
            operation_id=OperationId("operation-1"),
            context_id=_OWNER_CONTEXT,
            owner_run_id=_OWNER_RUN,
            identity=ShellInvocationIdentity(
                invocation_id="job-1",
                session_id="session-1",
                command=("printf", "done"),
            ),
            operation="shell.invocation",
            status=OperationOutcome.SUCCEEDED,
        ),
    )
    transform = HandleReadyPresentation()
    projected = transform(message, AgentViewContext())

    assert projected.data == {
        "operation_id": "operation-1",
        "status": "succeeded",
        "error_sentence": None,
        "handle_type": "ShellInvocationHandle",
        "call": None,
        "step": None,
        "line": None,
    }


def _goal_completion():
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    (owner,) = state.runs
    target_id = ContextId("child-context")
    operation_id = OperationId("context-goal-operation")
    operation = NativeOperationRecord(
        host_handle_source_operation_id=None,
        context_id=state.record.context_id,
        run_id=owner.invocation.run_id,
        operation_id=operation_id,
        origin=StepOperationOrigin(step_id=state.steps[-1].step_id),
        request=SyscallRequest(
            name=SyscallName("agents.create"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "identity": ContextGoalIdentity(context_id=target_id).model_dump(
                    mode="json"
                )
            },
        ),
        request_message_id=MessageId("context-request"),
        requested_at=OccurredAt(1),
        deadline_at=OccurredAt(100),
        phase=OperationPhase.EXECUTING,
    )
    state = state.model_copy(
        update={"operations": NativeOperationState(operations=(operation,))}
    )
    outcome = ContextGoalReturned(
        message_id=MessageId("goal-returned"),
        occurred_at=OccurredAt(2),
        execution_id=RunId("child-execution"),
        step_id=StepId("child-step"),
        value=python_value_ref("child-result"),
    )
    signature = ContextGoalSignature(
        creator=ContextGoalCreator(
            context_id=state.record.context_id,
            execution_id=owner.invocation.run_id,
            operation_id=operation_id,
        )
    )
    command = plan_context_goal_completion(target_id, signature, outcome, operation)
    return state, outcome, operation, command


def test_context_goal_outcome_and_result_share_one_durable_operation() -> None:
    state, target, operation, command = _goal_completion()
    operation_id = operation.operation_id
    owner = state.runs[-1]
    definition = next(
        item
        for item in context_commands(
            StepExecutionConfig(runtime_operation_timeout_seconds=30)
        )
        if item.name == command.name
    )
    assert definition.authorizer(command.data, state)
    messages = definition.decision(command.data, state)
    assert tuple(item.meta.name for item in messages) == (
        SYSCALL_SUCCEEDED,
        HANDLE_READY,
    )
    definitions = {item.name: item for item in context_message_definitions()}
    current: BaseModel = state
    for message in messages:
        current = definitions[message.meta.name].reducer(current, message)
    assert isinstance(current, ContextState)
    ready = HandleReady.model_validate(messages[1].data)
    assert (ready.context_id, ready.owner_run_id, ready.operation_id) == (
        state.record.context_id,
        owner.invocation.run_id,
        operation_id,
    )
    assert current.operations.require(
        operation_id
    ).succeeded_result.value == target.value.model_dump(mode="json")


@pytest.mark.anyio
async def test_handle_state_is_obtainable_by_logical_identity() -> None:
    handle = ShellSessionHandle(
        session_id="session-1", workdir="/work", rate=3, window=30.0
    )

    state = await handle.state()

    assert state["workdir"] == "/work"
    assert state["reference"] == "present"
    assert state["session"] == SessionState.OPEN.value


def _tool_result_message(*, tool_name: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("tool-result-1"),
            name=parse_message_name("plugin.tool-task.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("handle-behavior-test"),
            ),
            at=OccurredAt(5.0),
        ),
        data=PluginToolResultPayload(
            operation_id=OperationId("operation-1"),
            tool_name=tool_name,
            result=SyscallResult(value={"status": "started"}),
        ),
    )


def test_same_step_tool_result_stays_visible() -> None:
    message = _tool_result_message(tool_name="shell.spawn")
    presentation = build_plugin_tool_result_presentation(PluginName("tool-task"))
    context = AgentViewContext()

    visible = presentation.projector(message, context)

    assert visible is not None
    # No ToolDocsSnapshot in this context, so the recorded tool_name passes
    # through unresolved (`resolve_recorded_call_name` is not consulted); the
    # Agent view is `{tool, gist, error}`, not the persisted
    # `PluginToolResultPayload` (agent_projections.toml invariant 1). `error`
    # is `None` here (a full, unfiltered model dump; the mailbox text
    # renderer, not this projection, drops `None` fields).
    assert visible.data == {
        "tool": "shell.spawn",
        "gist": {"status": "started"},
        "error": None,
    }


def test_tool_result_projection_never_becomes_a_second_fact_authority() -> None:
    definition = build_plugin_tool_result_definition(
        PluginName("tool-task"), scope=MessageScope.CONTEXT
    )
    message = _tool_result_message(tool_name="shell.spawn")

    class _State(BaseModel):
        committed: str = "step done"

    state = _State()
    assert definition.reducer(state, message) is state


def test_context_result_takes_no_argument_in_its_call_or_its_declaration() -> None:
    """The value is read whole and indexed in Python."""

    declared = next(
        method for method in AgentHandle.contract.methods if method.name == "result"
    )
    get = inspect.getattr_static(AgentHandle, "result")

    assert list(inspect.signature(get.__call__).parameters) == ["self"]
    assert declared.kernel_ops == frozenset({OperationOperation.RESULT_READ.value})


@pytest.mark.anyio
async def test_context_result_reads_the_exact_goal_completion_and_refuses_keys(
    tmp_path: Path,
) -> None:
    async with native_creation_scenario(tmp_path) as scenario:
        caller, receipt, signature = await scenario.invoke(scenario.requested())
        owner = await scenario.opened.contexts.snapshot(caller.context_id)
        operation = owner.operations.require(caller.operation_id)
        target = ContextGoalReturned(
            message_id=MessageId("goal-returned"),
            occurred_at=OccurredAt(12),
            execution_id=RunId("child-execution"),
            step_id=StepId("child-step"),
            value=python_value_ref("child-result"),
        )
        command = plan_context_goal_completion(
            receipt.context_id, signature, target, operation
        )
        await scenario.opened.commands.submit(
            caller.context_id, command, deadline=actor_test_deadline()
        )
        boundary = NativeRunOperationBoundary(tmp_path)
        boundary.state = await scenario.opened.contexts.snapshot(caller.context_id)
        boundary.peers = scenario.opened.contexts
        assert operation.run_id is not None
        assert isinstance(operation.origin, StepOperationOrigin)

        class ActualPermissionLineage:
            async def lineage(self, context_id: ContextId):
                async with scenario.opened.configurations.current_lineage(
                    context_id
                ) as lineage:
                    return lineage

        boundary.template = replace(
            boundary.template,
            context_id=operation.context_id,
            run_id=operation.run_id,
            step_id=operation.origin.step_id,
            operation_origin=operation.origin,
            services=replace(
                boundary.template.services,
                instance_state=lambda: scenario.opened.instance.state,
                live_permissions=ContextLivePermissions(
                    operation.context_id, ActualPermissionLineage()
                ),
            ),
        )
        bind_handle_runtime(boundary)
        sandbox = _ShellSandbox(
            _driver(_ExternalShellFactory()),
            context_id=operation.context_id,
            run_id=operation.run_id,
            workdir=tmp_path,
            boundary=boundary,
        )
        set_sandbox_ctx(sandbox)
        handle = AgentHandle(**receipt.model_dump())

        value = await handle.result()

        assert value == target.value.model_dump(mode="json")
        assert handle.result_state is ResultState.COMPLETED
        with pytest.raises(TypeError):
            await handle.result(key="answer")


@pytest.mark.anyio
async def test_releasing_a_context_drops_the_invocation_spawned_through_its_handle(
    tmp_path: Path,
) -> None:
    pending = await _spawn_never_finishing_invocation(tmp_path)
    assert pending.driver.holds(
        pending.handle.identity_data(), context_id=pending.operations.context_id
    )
    await pending.driver.release_context(pending.operations.context_id)
    assert not pending.driver.holds(
        pending.handle.identity_data(), context_id=pending.operations.context_id
    )


@pytest.mark.anyio
async def test_settling_an_invocation_releases_its_live_resource_but_keeps_the_result(
    tmp_path,
    monkeypatch,
):
    completed = asyncio.Event()
    original = RunOwnedOperationExecutor.complete_handle_operation

    async def record(executor, completion):
        await original(executor, completion)
        completed.set()

    monkeypatch.setattr(RunOwnedOperationExecutor, "complete_handle_operation", record)
    pending = await _spawn_never_finishing_invocation(
        tmp_path, factory=_ExternalShellFactory(settle_invocations=True)
    )
    await asyncio.wait_for(completed.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS)
    try:
        result = await pending.handle
        assert result["exit_code"] == 0
        await pending.driver.release_context(pending.operations.context_id)
        assert await pending.handle == result
        assert not pending.driver.holds(
            pending.handle.identity_data(), context_id=pending.operations.context_id
        )
    finally:
        await pending.driver.shutdown()
