"""Visible tool values and failures retain evidence without duplicate Mailbox records.

Real sandbox Steps call builtin tools through the recorded dispatcher and SQLite
message log. Only the external operation executor is substituted. Returned Handle
identity, audit projection, refusal and syscall attribution remain observable;
synchronous values and errors are no longer repeated as Mailbox records (F2).

The invocation-boundary scenarios exercise authored gist/receipt planes and reject
invalid tool contracts with public exceptions (F7), retaining the original typed
contract failure in the internal outcome report.
"""

from __future__ import annotations

import base64
import json
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import pytest
from helpers.builtin_plugins import (
    builtin_plugin_package_snapshot,
    register_standard_plugins,
)
from helpers.conversation_state import conversation_of
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.python_values import InMemoryPythonValueRepository
from helpers.sandbox_process_launch import (
    compile_sandbox_process_launch,
)
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from hypothesis import example, given, settings
from hypothesis import strategies as st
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
from perdura.abi.execution.syscall import (
    OperationOrigin,
    OperationState,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.tool_outcome import (
    ToolOutcomeReport,
    ToolRaised,
    ToolReturned,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.gateway import IMConfiguredProfileRow, IMProfileStatus
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
)
from perdura.abi.plugin.tool_result import build_plugin_tool_result_definition
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.definition import ToolCallOutcome
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.specification import ToolEffect, ToolGist, ToolReturnKind
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    RecordedSandboxSyscallDispatcher,
    step_operation_origin,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import (
    SandboxContinueOutcome,
    SandboxFinishOutcome,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import invoke_visible_tool_async
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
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
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import (
    Command,
    CommandDefinition,
    CommandFingerprint,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import AppendReceipt, MessageLog
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.commands import RecordSyscallRequest
from perdura.kernel.syscall.definitions import (
    SyscallCommandDependencies,
    syscall_command_definitions,
    syscall_message_definitions,
)
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_PROCESS_REGISTRY: ProcessRegistry | None = None


# Only a test that runs a sandbox process starts a broker: a pure tool-boundary
# test has no process to own, and a broker start is a process launch the
# machine's load decides the length of.
@pytest.fixture
def _bind_process_registry(process_registry: ProcessRegistry) -> Iterator[None]:
    global _PROCESS_REGISTRY
    _PROCESS_REGISTRY = process_registry
    try:
        yield
    finally:
        _PROCESS_REGISTRY = None


def _required_process_registry() -> ProcessRegistry:
    if _PROCESS_REGISTRY is None:
        raise RuntimeError("test_tool_call_one_shape requires process_registry fixture")
    return _PROCESS_REGISTRY


_STEP_ID = StepId("step-1")
_STEP_INDEX = StepSeq(0)
# The Step that returns what the Step above observed. It raises no syscall of
# its own, so it needs no StepProjection in `_initial_state`.
_RETURN_STEP_ID = StepId("step-2")
_RETURN_STEP_INDEX = StepSeq(1)
_IM_PLUGIN = PluginName("im")
_PLUGIN_LIFECYCLE_PLUGIN = PluginName("plugin")
_VISIBLE_OWNERS = (_IM_PLUGIN, _PLUGIN_LIFECYCLE_PLUGIN)
_TOOL_RESULT_MESSAGES = frozenset(
    f"plugin.{owner}.tool_result" for owner in _VISIBLE_OWNERS
)
# The Agent calls comms.list_configured; the tool issues the im syscall.
_LIST_CONFIGURED_SYSCALL = "im.list_configured"
_LIST_CONFIGURED_TOOL = "comms.list_configured"
_PLUGIN_INSTALL = "workspace.plugins.install"


def _builtin_specs(
    package_name: str, module: str, tool_name: str
) -> tuple[BuiltinModuleSpec, ...]:
    package = next(
        package
        for package in builtin_plugin_package_snapshot()
        if str(package.manifest.name) == package_name
    )
    document = package.declarations
    if document is None:
        raise ValueError(
            "The Builtin fixture requires its admitted declaration document"
        )
    identity = plugin_package_root_store_for_tests().module_package(
        name=package.manifest.name,
        content_digest=package.content_digest,
        root=package.root,
    )
    tools = tuple(
        tool.model_copy(update={"package": identity})
        for surface in document.tools
        if surface.module == module
        for tool in surface.tools
        if tool.contract.name == tool_name
    )
    handles = tuple(
        handle.model_copy(
            update={"binding": handle.binding.model_copy(update={"package": identity})}
        )
        for surface in document.tools
        for handle in surface.handles
    )
    return (BuiltinModuleSpec(module_name=module, tools=tools, handles=handles),)


_IM_MODULE_SPECS = _builtin_specs("im", "comms", "list_configured")

# `PluginInstallTool` is the exemplar for "one visible tool call, two real
# syscalls": like the deleted `ReplaceTool` (`file.read` then `file.replace`)
# it issues `plugin_prepare_install` then `plugin_install` sequentially, and
# its `_call` helper raises `ValueError` locally when a syscall's own result
# is malformed -- the same "the tool refuses by itself" shape `ReplaceTool`
# used to demonstrate with a missing `old_string`.
_PLUGIN_MODULE_SPECS = _builtin_specs("plugin", "workspace.plugins", "install")

# A return is its own block, so none of the programs
# below returns: each makes its visible tool call and binds `report`, and
# `_RETURN_REPORT_PROGRAM` is submitted as a second Step that returns it. The
# calling Step's outcome is where the ToolCallRecord lands and the returning
# Step's outcome is where the namespace payload lands, so `_run_step` reads
# each plane from the Step that actually produced it.
#
# Every report is built by the calling Step rather than assembled inside the
# returned expression: condition 2 forbids a Call, an Await and a
# comprehension there, and `type(x).__name__`, `repr(error)`, `str(...)` and
# the list comprehensions below are all of the first or third kind.
_RETURN_REPORT_PROGRAM = "return report"

# One Agent statement, two Agent-visible planes: `profiles` is the namespace
# value and the same call's mailbox entry is the control plane.
_LIST_CONFIGURED_PROGRAM = (
    "profiles = await comms.list_configured()\n"
    "report = {\n"
    "    'namespace_types': [type(profile).__name__ for profile in profiles],\n"
    "    'namespace_identities': [\n"
    "        [profile.platform, profile.name] for profile in profiles\n"
    "    ],\n"
    "    'namespace_source_scopes': [profile.scope for profile in profiles],\n"
    "}"
)

# The Agent catches the tool's own failure, so the Step still completes and
# every plane can be read from the same call. It reports the typed fields its
# own exception carries, which is what the mailbox is compared against.
_FAILING_LIST_CONFIGURED_PROGRAM = (
    "try:\n"
    "    await comms.list_configured()\n"
    "except Exception as error:\n"
    "    report = {\n"
    "        'namespace_error': repr(error),\n"
    "        'namespace_error_code': str(error.error.code),\n"
    "        'namespace_error_summary': error.error.developer.summary,\n"
    "    }\n"
    "else:\n"
    "    report = {'namespace_error': None}"
)

# The tool itself refuses: workspace.plugins.install's `_call` helper raises ValueError
# locally when a syscall's own result is not a JSON object, before the tool
# body ever reaches its second syscall -- so nothing minted the failure but
# the tool body.
_FAILING_LIST_CONFIGURED_PROGRAM_LOCAL = (
    "try:\n"
    "    await comms.list_configured()\n"
    "except Exception as error:\n"
    "    report = {'namespace_error': repr(error)}\n"
    "else:\n"
    "    report = {'namespace_error': None}"
)

_FAILING_PLUGIN_INSTALL_PROGRAM = (
    "try:\n"
    "    await workspace.plugins.install('/tmp/fake-plugin.zip')\n"
    "except Exception as error:\n"
    "    report = {'namespace_error': repr(error)}\n"
    "else:\n"
    "    report = {'namespace_error': None}"
)

# workspace.plugins.install raises two syscalls of its own — plugin_prepare_install then
# plugin_install — and still is one visible tool call.
_PLUGIN_INSTALL_PROGRAM = (
    "outcome = await workspace.plugins.install('/tmp/fake-plugin.zip')\n"
    "report = {\n"
    "    'namespace_type': type(outcome).__name__,\n"
    "    'namespace_name': outcome['name'],\n"
    "    'namespace_status': str(outcome['status']),\n"
    "}"
)


def _message_definitions() -> EffectiveMessageDefinitionRegistry:
    bootstrap = MessageDefinitionRegistry()
    for definition in syscall_message_definitions(reduce_syscall_message):
        bootstrap.register(definition)
    for owner in _VISIBLE_OWNERS:
        bootstrap.register(
            build_plugin_tool_result_definition(owner, scope=MessageScope.CONTEXT)
        )
    bootstrap.close()
    definitions, _installer = compose_effective_message_definition_registry(bootstrap)
    return definitions


def _initial_state() -> ContextState:
    record = ContextRecord(
        context_id=_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Tool shape integration Context",
        goal="Keep a visible tool call consistent across all Agent-visible planes",
        lifecycle=ContextLifecycle.OPEN,
        opened_message_id=MessageId("context-opened"),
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
    run = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            operation_id=OperationId("run-admitted"),
        ),
        responsible_endpoint_id=EndpointId("context:context-1"),
        driver=LlmDriverSpec(description="Tool shape integration test"),
        configuration=resolve_context(ContextLineage(nodes=(record,))),
        step_ids=(_STEP_ID,),
        attempt=AttemptOrdinal(1),
        phase=RunPhase.RUNNING,
        system_recovery_ceiling=3,
    )
    return ContextState(
        record=record,
        runs=(run,),
        steps=(step,),
        conversation=conversation_of((step,)),
    )


def _select_operations(state: BaseModel) -> OperationState:
    if not isinstance(state, ContextState):
        raise TypeError(f"unexpected actor state type={type(state).__name__!r}")
    return state.operations


def _origin_is_active(command: RecordSyscallRequest, state: BaseModel) -> bool:
    del command, state
    return True


def _plugin_is_active(name: PluginName, run_id: RunId, state: BaseModel) -> bool:
    del run_id, state
    return name in _VISIBLE_OWNERS


def _command_definitions(
    definitions: EffectiveMessageDefinitionRegistry,
) -> dict[str, CommandDefinition]:
    """The production syscall Command deciders, keyed by Command name.

    Visible emission is validated here exactly as the Context actor validates it, so
    the mailbox Message this test reads is the Message production would commit.
    """

    return {
        str(definition.name): definition
        for definition in syscall_command_definitions(
            SyscallCommandDependencies(
                state_selector=_select_operations,
                active_origin_validator=_origin_is_active,
                visible_plugin_validator=_plugin_is_active,
                message_definitions=definitions,
                terminal_settlement_planner=lambda state, batch: (),
                terminal_settlement_message_names=frozenset(),
            )
        )
    }


@dataclass
class _MessageLogAccess:
    """Real deciders and reducers over one real message log."""

    log: MessageLog
    commands: dict[str, CommandDefinition]
    state: ContextState = field(default_factory=_initial_state)
    commit_lock: anyio.Lock = field(default_factory=anyio.Lock)

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != _CONTEXT_ID:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        return self.state

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if context_id != _CONTEXT_ID:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        del deadline
        async with self.commit_lock:
            definition = self.commands.get(str(command.name))
            if definition is None:
                raise AssertionError(f"unexpected command: {command.name}")
            messages = definition.decision(command.data, self.state)
            operations = self.state.operations
            for message in messages:
                # The visible sibling is routed by its own registered definition,
                # whose reducer claims no operation-state authority, exactly as
                # the JobActor routes each Message by its definition.
                if str(message.meta.name) in _TOOL_RESULT_MESSAGES:
                    continue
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


@dataclass
class _KernelOpBackend:
    """The kernel-operation edge behind the tools under test.

    This is the external boundary of the Step, not the boundary the defect
    lives on: the tool body, the sandbox crossing and the recorded dispatcher
    are all the production ones. The tool-outcome boundary never reaches here,
    which is itself part of what these scenarios assert — it is not an external
    effect and has no provider to route to.
    """

    outcomes: Mapping[str, RecordedSyscallOutcome]
    requests: list[str] = field(default_factory=list)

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
        del operation_id, origin, step_id, deadline, step_index
        name = str(request.name)
        self.requests.append(name)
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
        outcome = self.outcomes.get(name)
        if outcome is None:
            raise ValueError(f"unexpected syscall for this scenario name={name!r}")
        return outcome


def _succeeds(value: JsonValue) -> RecordedSyscallOutcome:
    return RecordedSyscallSuccess(result=SyscallResult(value=value))


def _im_registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            registry=registry,
        )
    )
    return registry


async def _sandbox_process(
    runtime_root: Path,
    hub: ZMQHub,
    module_specs: tuple[BuiltinModuleSpec, ...],
) -> SandboxProcess:
    packages = tuple(
        package
        for module in module_specs
        for package in (
            *(tool.package for tool in module.tools),
            *(handle.binding.package for handle in module.handles),
            module.module_handle_factory.package
            if module.module_handle_factory is not None
            else None,
        )
        if package is not None
    )
    source_paths = tuple(
        dict.fromkeys(
            str(path.resolve())
            for package in packages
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
        workdir=runtime_root,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        boundary=boundary,
        runtime_root=runtime_root / "runtime",
        environment_root=runtime_root / "environment",
        media_inputs_root=runtime_root / "runtime" / "media-inputs",
        private_root=runtime_root / ".perdura",
        runtime_ro_paths=tuple(Path(path) for path in source_paths),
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
            security_config=SecurityConfig(sandbox_silence_timeout=30.0),
            runtime_identity=str(_RUN_ID),
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            zmq_hub=hub,
            silence_timeout=30.0,
            process_boundary=ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.MANAGED_PROCESS,
                guarantees=(
                    ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
                    ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
                ),
            ),
            process_registry=_required_process_registry(),
            builtin_module_specs=module_specs,
            venv_python=Path(sys.executable),
            sandbox_ctx_setter_spec=CallableBindingSpec(
                module="perdura.abi.execution.current_context",
                callable="set_sandbox_ctx",
            ),
        )
    )


@dataclass(frozen=True)
class _ObservedPlanes:
    """The three destinations of one visible tool call."""

    namespace: JsonObject
    audit: JsonValue
    audit_error: str | None
    mailbox: tuple[JsonObject, ...]
    kernel_requests: tuple[str, ...]
    invocation_key: str
    syscall_invocation_keys: tuple[str | None, ...]
    committed: str


async def _run_step(
    tmp_path: Path,
    *,
    program: str,
    module_specs: tuple[BuiltinModuleSpec, ...],
    outcomes: Mapping[str, RecordedSyscallOutcome],
    tool_name: str,
) -> _ObservedPlanes:
    """Run the calling Step, then the Step that returns what it observed.

    The two planes now come from two outcomes. The visible tool call is
    recorded on the calling Step's own outcome, because that is the Step that
    made it; the namespace payload arrives on the returning Step's outcome,
    because a return is its own block. Reading either
    from the wrong outcome would silently observe nothing, so each is read from
    the Step that produced it and the other Step's shape is asserted too.
    """

    runtime_root = tmp_path / "runtime"
    runtime_root.mkdir(parents=True, exist_ok=True)
    definitions = _message_definitions()
    log = await SQLiteMessageLog.create_exclusive(
        tmp_path / "context.db",
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(_CONTEXT_ID)),
        initial_plan=plan_initial_context_state(_initial_state()),
    )
    registry = _im_registry()
    hub = ZMQHub()
    process = await _sandbox_process(runtime_root, hub, module_specs)
    backend = _KernelOpBackend(outcomes)
    try:
        access = _MessageLogAccess(log, _command_definitions(definitions))
        process.set_syscall_handler(
            RecordedSandboxSyscallDispatcher(
                goal_grants=GoalApprovalGrants(),
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                access=access,
                executor=backend,
                argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
                visible_tool_owner=registry.resolve_visible_tool_result_owner,
                result_authority=registry.resolve_callable_result_authority,
                hook_registry=RuntimeHookRegistry(),
                clock=lambda: OccurredAt(1.0),
                origin_resolver=step_operation_origin,
                value_repository=InMemoryPythonValueRepository(),
            )
        )
        await process.start()
        calling_outcome = await process.exec_step(
            step_id=_STEP_ID,
            step_index=_STEP_INDEX,
            canonical_code=program.replace(
                "__NOTES_PATH__", repr(str(runtime_root / "notes.txt"))
            ),
            first_operation_ordinal=2,
            deadline_at=OccurredAt(time.time() + 60.0),
            kill_at=OccurredAt(time.time() + 60.0),
        )
        returning_outcome = await process.exec_step(
            step_id=_RETURN_STEP_ID,
            step_index=_RETURN_STEP_INDEX,
            canonical_code=_RETURN_REPORT_PROGRAM,
            first_operation_ordinal=2,
            deadline_at=OccurredAt(time.time() + 60.0),
            kill_at=OccurredAt(time.time() + 60.0),
        )
    finally:
        await process.aclose()
        await hub.stop()

    try:
        committed = await log.read_after(LogPosition(0), limit=500)
    finally:
        await log.close()

    if not isinstance(calling_outcome, SandboxContinueOutcome):
        raise AssertionError(
            "the reproduction Step that makes the visible call binds its report "
            "and ends without returning, so the call is recorded on its own "
            f"outcome; outcome={calling_outcome!r}"
        )
    if not isinstance(returning_outcome, SandboxFinishOutcome):
        raise AssertionError(
            "the returning Step must finish with the Agent's own return value; "
            f"outcome={returning_outcome!r}"
        )
    projection = returning_outcome.public_projection
    if projection is None:
        raise AssertionError("The returning Step requires a public JSON projection")
    namespace = projection.value
    if not isinstance(namespace, Mapping):
        raise AssertionError(
            "the reproduction Agent program returns a mapping of namespace facts; "
            f"actual_type={type(namespace).__name__} value={namespace!r}"
        )
    tool_calls = [
        record for record in calling_outcome.tool_calls if record.tool_name == tool_name
    ]
    if len(tool_calls) != 1:
        raise AssertionError(
            f"the reproduction Step makes exactly one visible {tool_name} call; "
            f"recorded={[record.tool_name for record in calling_outcome.tool_calls]!r}"
        )
    if returning_outcome.tool_calls:
        raise AssertionError(
            "the returning block holds no call at all, so it records none; "
            f"recorded={[record.tool_name for record in returning_outcome.tool_calls]!r}"
        )
    return _ObservedPlanes(
        namespace={str(key): value for key, value in namespace.items()},
        audit=tool_calls[0].result,
        audit_error=tool_calls[0].error,
        mailbox=_visible_tool_results(committed),
        kernel_requests=tuple(backend.requests),
        invocation_key=tool_calls[0].invocation_key,
        syscall_invocation_keys=_tool_syscall_invocation_keys(committed, tool_name),
        committed=json.dumps(
            [message.model_dump(mode="json") for _, _, message in committed],
            sort_keys=True,
        ),
    )


async def _run_list_configured(
    tmp_path: Path,
    entries: tuple[JsonValue, ...],
    *,
    program: str = _LIST_CONFIGURED_PROGRAM,
) -> _ObservedPlanes:
    return await _run_step(
        tmp_path,
        program=program,
        module_specs=_IM_MODULE_SPECS,
        outcomes={_LIST_CONFIGURED_SYSCALL: _succeeds(list(entries))},
        tool_name=_LIST_CONFIGURED_TOOL,
    )


def _visible_tool_results(
    committed: Sequence[tuple[object, object, Message]],
) -> tuple[JsonObject, ...]:
    return tuple(
        message.model_dump(mode="json")["data"]
        for _, _, message in committed
        if str(message.meta.name) in _TOOL_RESULT_MESSAGES
    )


def _tool_syscall_invocation_keys(
    committed: Sequence[tuple[object, object, Message]],
    tool_name: str,
) -> tuple[str | None, ...]:
    """Which invocation each recorded request attributes itself to."""

    keys: list[str | None] = []
    for _, _, message in committed:
        if str(message.meta.name) != "syscall.requested":
            continue
        data = message.model_dump(mode="json")["data"]
        request = data["request"]
        if request["tool_name"] != tool_name:
            continue
        keys.append(request["invocation_key"])
    return tuple(keys)


def _listed_row(*, platform: str, name: str, scope: OwnerScopeKind) -> JsonValue:
    """One row as the provider states it: built by the row contract itself."""

    return IMConfiguredProfileRow(
        platform=platform,
        name=name,
        scope=scope,
        status=IMProfileStatus.CONFIGURED,
        generation_id="",
        failure_stage="",
        last_error_type="",
        last_error="",
        guide="",
        ingress_mechanisms=(),
        inbound_supported=False,
        outbound_supported=True,
        attachment_supported=False,
        reply_addressable=True,
        requires_user_first_message=False,
    ).model_dump(mode="json")


_WELL_FORMED_ENTRIES: tuple[JsonValue, ...] = (
    _listed_row(platform="weixin", name="main", scope=OwnerScopeKind.CONTEXT),
    _listed_row(platform="email", name="default", scope=OwnerScopeKind.INSTANCE),
)

_UNREADABLE_MARKER = "shape-scenario-002-unreadable-profile"

_ENTRIES_WITH_ONE_UNREADABLE: tuple[JsonValue, ...] = (
    _WELL_FORMED_ENTRIES[0],
    # No usable profile identity, so no IMConfiguredProfileHandle can be built
    # from it. EMPTY-DISTINGUISHABLE-001..006 made this a refusal rather than a
    # silent drop: a tool that cannot read its own success payload raises, so a
    # short list always means the backend returned a short list and never means
    # the tool threw a row away without saying so.
    {
        "platform": "",
        "name": "",
        "status": "configured",
        "guide": _UNREADABLE_MARKER,
    },
)


@pytest.mark.usefixtures("_bind_process_registry")
@pytest.mark.asyncio
async def test_one_tool_call_presents_one_shape_across_agent_visible_planes(
    tmp_path: Path,
) -> None:
    """F2: returned handles remain usable and audited without a duplicate delivery."""

    planes = await _run_list_configured(tmp_path, _WELL_FORMED_ENTRIES)

    assert planes.namespace["namespace_types"] == [
        "IMConfiguredProfileHandle",
        "IMConfiguredProfileHandle",
    ]
    assert planes.namespace["namespace_identities"] == [
        ["weixin", "main"],
        ["email", "default"],
    ]
    assert planes.namespace["namespace_source_scopes"] == ["context", "instance"]

    assert planes.mailbox == ()
    assert isinstance(planes.audit, list)
    assert [
        [entry["platform"], entry["name"]]
        for entry in planes.audit
        if isinstance(entry, dict)
    ] == planes.namespace["namespace_identities"]


@pytest.mark.usefixtures("_bind_process_registry")
@pytest.mark.asyncio
async def test_a_row_the_tool_cannot_read_refuses_rather_than_dropping_it(
    tmp_path: Path,
) -> None:
    """SHAPE-SCENARIO-002: an unreadable row is refused, not silently dropped.

    The scenario this once asserted -- the tool examines a malformed row, drops
    it, and shows the Agent a shorter list -- is exactly what
    EMPTY-DISTINGUISHABLE-001..006 removed. A silently shortened list is
    indistinguishable from a genuinely shorter backend reply, so the tool now
    refuses instead, and what the Agent sees is the refusal.
    """

    planes = await _run_list_configured(
        tmp_path,
        _ENTRIES_WITH_ONE_UNREADABLE,
        program=_FAILING_LIST_CONFIGURED_PROGRAM_LOCAL,
    )

    error = planes.namespace["namespace_error"]
    assert isinstance(error, str) and error.startswith("ValueError("), (
        "the tool must refuse the row it cannot read, naming why; "
        f"namespace={planes.namespace!r}"
    )
    assert planes.mailbox == ()
    assert planes.audit_error == error
    assert planes.audit is None


@pytest.mark.usefixtures("_bind_process_registry")
@pytest.mark.asyncio
async def test_a_returned_handle_presents_its_own_projection_in_the_audit(
    tmp_path: Path,
) -> None:
    """SHAPE-SCENARIO-001: a Handle is shown as a Handle, not as a raw mapping."""

    planes = await _run_list_configured(tmp_path, _WELL_FORMED_ENTRIES)

    audit_value = planes.audit
    assert planes.mailbox == ()
    assert isinstance(audit_value, list)
    entries = [entry for entry in audit_value if isinstance(entry, Mapping)]
    assert len(entries) == 2, audit_value
    assert [entry["handle_type"] for entry in entries] == [
        "IMConfiguredProfileHandle",
        "IMConfiguredProfileHandle",
    ], audit_value
    assert all("handle_states" in entry for entry in entries), audit_value


@pytest.mark.usefixtures("_bind_process_registry")
@pytest.mark.asyncio
async def test_one_tool_call_does_not_repost_results_however_many_syscalls_it_raises(
    tmp_path: Path,
) -> None:
    """F2: a three-syscall tool returns and audits its value without reposting it."""

    planes = await _run_step(
        tmp_path,
        program=_PLUGIN_INSTALL_PROGRAM,
        module_specs=_PLUGIN_MODULE_SPECS,
        outcomes={
            "plugin_prepare_install": _succeeds(
                {
                    "name": "demo-plugin",
                    "version": "1.0.0",
                    "content_digest": "abc123",
                    "facts": {"description": "Demo", "ui": False},
                }
            ),
            "workspace.plugins.enable": _succeeds({"context_id": "enabled-here"}),
            "plugin_install": _succeeds(
                {
                    "name": "demo-plugin",
                    "version": "1.0.0",
                    "content_digest": "abc123",
                    "artifact_location": "catalog",
                    "status": "installed",
                }
            ),
        },
        tool_name=_PLUGIN_INSTALL,
    )

    assert planes.namespace == {
        "namespace_type": "dict",
        "namespace_name": "demo-plugin",
        "namespace_status": "installed",
    }
    assert [name for name in planes.kernel_requests if name.startswith("plugin_")] == [
        "plugin_prepare_install",
        "plugin_install",
    ], planes.kernel_requests
    assert planes.mailbox == ()
    assert planes.audit == {
        "name": "demo-plugin",
        "version": "1.0.0",
        "content_digest": "abc123",
        "artifact_location": "catalog",
        "status": "installed",
        "app_link": None,
    }


@pytest.mark.usefixtures("_bind_process_registry")
@pytest.mark.asyncio
async def test_a_failing_tool_call_presents_one_error_shape(
    tmp_path: Path,
) -> None:
    """SHAPE-SCENARIO-004: one error shape, and the audit keeps the call's facts."""

    planes = await _run_step(
        tmp_path,
        program=_FAILING_LIST_CONFIGURED_PROGRAM,
        module_specs=_IM_MODULE_SPECS,
        outcomes={
            _LIST_CONFIGURED_SYSCALL: RecordedSyscallFailure(
                error=SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("gateway_unreachable"),
                    developer=DeveloperDiagnostic(
                        summary="the gateway store refused the read"
                    ),
                    agent_sentence="the gateway store refused the read",
                    details={},
                )
            )
        },
        tool_name=_LIST_CONFIGURED_TOOL,
    )

    namespace_error = planes.namespace["namespace_error"]
    assert isinstance(namespace_error, str)
    assert namespace_error.startswith("OperationFailed(")
    assert planes.audit_error == namespace_error

    assert planes.mailbox == ()
    assert planes.namespace["namespace_error_code"] == "gateway_unreachable"
    assert planes.audit is None


@pytest.mark.usefixtures("_bind_process_registry")
@pytest.mark.asyncio
async def test_a_tool_that_refuses_by_itself_still_presents_one_error(
    tmp_path: Path,
) -> None:
    """F2/F7: a local refusal is caught and audited without a duplicate delivery."""

    planes = await _run_step(
        tmp_path,
        program=_FAILING_PLUGIN_INSTALL_PROGRAM,
        module_specs=_PLUGIN_MODULE_SPECS,
        outcomes={"plugin_prepare_install": _succeeds("not-a-json-object")},
        tool_name=_PLUGIN_INSTALL,
    )

    namespace_error = planes.namespace["namespace_error"]
    assert isinstance(namespace_error, str)
    assert namespace_error.startswith("ValueError("), namespace_error
    assert planes.audit_error == namespace_error
    assert planes.kernel_requests.count("plugin_install") == 0, (
        "the tool refused before its second syscall; "
        f"requests={planes.kernel_requests!r}"
    )

    assert planes.mailbox == ()
    assert planes.audit is None


@pytest.mark.usefixtures("_bind_process_registry")
@pytest.mark.asyncio
async def test_a_syscall_still_names_the_invocation_that_raised_it(
    tmp_path: Path,
) -> None:
    """Removing synchronous Mailbox copies preserves syscall attribution."""

    planes = await _run_list_configured(tmp_path, _WELL_FORMED_ENTRIES)

    assert planes.syscall_invocation_keys == (
        planes.invocation_key,
        planes.invocation_key,
    ), (
        "both the tool's own syscall and its outcome boundary attribute "
        "themselves to the invocation that raised them; "
        f"observed={planes.syscall_invocation_keys!r} "
        f"invocation_key={planes.invocation_key!r}"
    )


class _RecordingInvocationContext:
    """The runtime seam the invocation boundary publishes both planes through.

    Everything above it is production: the invoker, the outcome split, the
    projection and the redaction. What lands here is exactly what the Step's
    audit and the Host each receive for one call.
    """

    def __init__(self) -> None:
        self.tool_calls: list[dict[str, object]] = []
        self.tool_outcome_reports: list[ToolOutcomeReport] = []

    @contextmanager
    def tool_scope(self, tool_name: str, effect: ToolEffect | None) -> Iterator[None]:
        del effect
        del tool_name
        yield None

    def append_tool_call(
        self,
        *,
        invocation: object,
        args: object,
        result: JsonValue,
        duration_ms: float,
        error: str | None,
    ) -> None:
        del invocation, args, duration_ms
        self.tool_calls.append({"result": result, "error": error})

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        self.tool_outcome_reports.append(report)


async def _invoke(
    context: _RecordingInvocationContext,
    fn: Callable[[], Awaitable[object]],
    gist: ToolGist | None = ToolGist.VALUE,
) -> object:
    contract_payload = {"return_kind": ToolReturnKind.VALUE.value}
    if gist is not None:
        contract_payload["gist"] = gist.value
    return await invoke_visible_tool_async(
        context,
        tool_name="probe.call",
        signature="await probe.call() -> object",
        description="A visible call whose return value this scenario chooses.",
        contract_payload=contract_payload,
        fn=fn,
        call_args=(),
        call_kwargs={},
    )


def _reported_value(context: _RecordingInvocationContext) -> JsonValue:
    reports = context.tool_outcome_reports
    if len(reports) != 1:
        raise AssertionError(
            "one visible tool call reports its outcome exactly once; "
            f"reports={reports!r}"
        )
    report = reports[0]
    if not isinstance(report, ToolReturned):
        raise AssertionError(f"expected a returned outcome; report={report!r}")
    return report.value


_PROBE_HANDLE = IMConfiguredProfileHandle(
    platform="weixin",
    name="main",
    owner_context_id=_CONTEXT_ID,
)


@pytest.mark.asyncio
async def test_a_tool_call_outcome_gives_each_plane_what_the_tool_authored() -> None:
    """GIST-PLANE-001: the code, the row and the audit each take their own plane."""

    context = _RecordingInvocationContext()
    returned = {"alpha": "the value"}
    gist = {"alpha": "the value", "beta": "guidance"}

    async def tool() -> ToolCallOutcome[dict[str, str]]:
        return ToolCallOutcome(
            return_value=returned, gist=gist, receipt_payload=_PROBE_HANDLE
        )

    namespace = await _invoke(context, tool, ToolGist.DIGEST)

    assert namespace is returned, "the namespace receives return_value"
    assert _reported_value(context) == gist, (
        f"the tool_result carries the gist; reported={_reported_value(context)!r}"
    )
    audit = context.tool_calls[0]["result"]
    assert isinstance(audit, Mapping)
    assert audit["handle_type"] == "IMConfiguredProfileHandle", (
        f"the audit receives receipt_payload; audit={audit!r}"
    )


def _raised_report(context: _RecordingInvocationContext) -> ToolRaised:
    reports = context.tool_outcome_reports
    if len(reports) != 1 or not isinstance(reports[0], ToolRaised):
        raise AssertionError(f"expected one raised outcome; reports={reports!r}")
    return reports[0]


@pytest.mark.asyncio
async def test_a_digest_callable_that_returns_a_plain_value_is_refused() -> None:
    """GIST-DECLARED: nothing makes a value the gist of a callable that declared a digest."""

    context = _RecordingInvocationContext()

    async def tool() -> dict[str, str]:
        return {"alpha": "the value"}

    with pytest.raises(ValueError):
        await _invoke(context, tool, ToolGist.DIGEST)

    assert _raised_report(context).exception_type == "ToolGistContractError"


@pytest.mark.asyncio
async def test_a_value_callable_cannot_author_another_gist() -> None:
    """GIST-DECLARED: a callable that declared its value as its gist reports that value."""

    context = _RecordingInvocationContext()

    async def tool() -> ToolCallOutcome[dict[str, str]]:
        return ToolCallOutcome(
            return_value={"alpha": "the value"},
            gist={"alpha": "something else"},
            receipt_payload=None,
        )

    with pytest.raises(ValueError):
        await _invoke(context, tool, ToolGist.VALUE)

    assert _raised_report(context).exception_type == "ToolGistContractError"


@pytest.mark.asyncio
async def test_a_callable_that_declares_no_form_is_refused_at_the_boundary() -> None:
    """GIST-DECLARED: an emitting call with no declared form reports no value."""

    context = _RecordingInvocationContext()

    async def tool() -> str:
        return "the value"

    with pytest.raises(ValueError):
        await _invoke(context, tool, None)

    assert _raised_report(context).exception_type == "ToolGistContractError"


def _count_handles(value: object) -> int:
    if isinstance(value, BaseHandle):
        return 1
    if isinstance(value, Mapping):
        return sum(_count_handles(item) for item in value.values())
    if isinstance(value, list | tuple):
        return sum(_count_handles(item) for item in value)
    return 0


_RETURN_VALUES = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(min_value=-1000, max_value=1000),
        st.text(alphabet="abc", max_size=4),
        st.just(_PROBE_HANDLE),
    ),
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(
            st.sampled_from(("alpha", "beta", "nested")),
            children,
            max_size=3,
        ),
    ),
    max_leaves=6,
)


@given(value=_RETURN_VALUES)
@example(value=None)
@example(value=[])
@example(value={})
@example(value=_PROBE_HANDLE)
@example(value={"nested": {"alpha": [_PROBE_HANDLE]}})
@settings(deadline=None, max_examples=60)
def test_both_agent_visible_planes_derive_from_the_one_returned_value(
    value: object,
) -> None:
    """SHAPE-SCENARIO-006: whatever a tool returns, both planes derive from it."""

    context = _RecordingInvocationContext()

    async def probe() -> object:
        return value

    namespace = anyio.run(_invoke, context, probe)
    reported = _reported_value(context)
    audit = context.tool_calls[0]["result"]

    assert namespace is value, "the namespace holds the tool's own object"
    assert reported == audit, (
        "the mailbox and the audit describe one call one way; "
        f"reported={reported!r} audit={audit!r}"
    )
    assert json.loads(json.dumps(reported)) == reported, (
        f"an Agent-visible plane carries JSON; reported={reported!r}"
    )
    assert json.dumps(reported).count('"handle_type"') == _count_handles(value), (
        "every Handle presents its own projection wherever it appears; "
        f"reported={reported!r} value={value!r}"
    )


pytestmark = pytest.mark.contract_family("runtime.execution")
