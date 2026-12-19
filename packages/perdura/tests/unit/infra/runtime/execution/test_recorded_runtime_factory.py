from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.syscall import (
    OperationOrigin,
    RecordedSyscallOutcome,
    SyscallError,
    SyscallRequest,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.recorded_step_decision import UncommittedStepInputProvider
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.runtime.execution.live_step_execution import LiveAgentStepExecution
from perdura.infra.runtime.execution.recorded_runtime_factory import (
    RecordedLiveStepExecutionFactory,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    SandboxSyscallExecutor,
)
from perdura.infra.runtime.execution.sandbox_step_adapter import SandboxStepProcess
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    NativeExecutionContextBuilder,
)
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import HostApprovalGrants
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.execution.namespace_generation import NamespacePayloadChecksum
from perdura.kernel.execution.namespace_state import StepRuntimePreparation
from perdura.kernel.execution.python_value import PythonValueRepository
from perdura.kernel.run.models import RunInvocation
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from returns.result import Result


class _Access:
    def __init__(self, state: ContextState) -> None:
        self.state = state

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("Unexpected Context owner")
        return self.state

    async def submit(self, context_id, command, *, deadline):
        raise AssertionError(f"Unexpected submit: {context_id} {command.name}")

    def subscribe(self, context_id):
        raise AssertionError(f"Unexpected subscription: {context_id}")

    async def get_message(self, context_id, message_id):
        raise AssertionError(f"Unexpected read: {context_id} {message_id}")

    async def read_after(self, context_id, position, *, limit):
        raise AssertionError(f"Unexpected history read: {context_id} {position}")


class _Queries:
    def __init__(self) -> None:
        dispatcher = VFSDispatcher()
        self.view = ContextPluginRuntimeView(
            PluginRegistry(),
            RuntimeDriverRegistry(dispatcher, browser_driver=None),
            dispatcher,
            (),
        )

    def runtime_for(self, configuration):
        if configuration.plugins:
            raise ValueError("This composition has no Plugin package pins")
        return self.view


class _Provider(UncommittedStepInputProvider):
    async def produce(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, SyscallError]:
        del deadline
        raise AssertionError(f"unexpected input: {execution.step_id} {snapshot}")


class _Executor(SandboxSyscallExecutor):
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
        raise AssertionError(f"unexpected effect: {request.name}")

    async def build_context(
        self,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> StepKernelCtx:
        raise AssertionError(
            "This composition fixture cannot build a native File effect context"
        )


@dataclass
class _Process(SandboxStepProcess):
    closed: bool = False
    values: PythonValueRepository | None = None

    def bind_python_value_repository(self, repository: PythonValueRepository) -> None:
        self.values = repository

    async def start(self) -> None:
        raise AssertionError("unexpected start")

    async def exec_step(self, **kwargs: object):
        raise AssertionError(f"unexpected execute: {kwargs}")

    def set_syscall_handler(self, handler: object | None) -> None:
        del handler

    async def dump_current_task_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes | None:
        del held_buffers
        return None

    async def restore_current_task_namespace(self, payload: bytes) -> None:
        del payload

    async def observe_data_plane_namespace(
        self,
        *,
        value_limit: int,
    ) -> AgentDataPlaneNamespaceObservation:
        raise AssertionError(f"unexpected observation: {value_limit}")

    async def prepare_step_runtime(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        raise AssertionError(f"unexpected preparation: {preparation.step}")

    async def aclose(self) -> None:
        self.closed = True


class _PreparationResolver:
    def resolve(self, execution: CommittedStepExecution) -> StepRuntimePreparation:
        raise AssertionError(f"unexpected preparation: {execution.step_id}")


@dataclass
class _Factories:
    calls: list[tuple[str, Path, RunActivation, ContextFilesystemProjection]] = field(
        default_factory=list
    )
    process: _Process = field(default_factory=_Process)
    executor_instance: _Executor = field(default_factory=_Executor)

    def step_input(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> _Provider:
        self.calls.append(("input", instance_root, activation, filesystem))
        return _Provider()

    def executor(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> _Executor:
        self.calls.append(("effect", instance_root, activation, filesystem))
        return self.executor_instance

    def sandbox(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
        execution_context_builder: NativeExecutionContextBuilder,
    ) -> _Process:
        self.execution_context_builder = execution_context_builder
        self.calls.append(("sandbox", instance_root, activation, filesystem))
        return self.process

    def preparation(
        self,
        *,
        instance_root: Path,
        activation: RunActivation,
        filesystem: ContextFilesystemProjection,
    ) -> _PreparationResolver:
        self.calls.append(("preparation", instance_root, activation, filesystem))
        return _PreparationResolver()


def _state() -> ContextState:
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=ContextId("owner"),
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                goal="",
                opened_message_id=MessageId("opened"),
            ),
        )
    )
    lineage = ContextLineage(nodes=(state.record,))
    return admit_run(
        state,
        RunInvocation(
            context_id=state.record.context_id,
            run_id=RunId("run"),
            operation_id=OperationId("admit"),
        ),
        lineage,
        configuration=resolve_context(
            lineage, defaults=ExecutionSettings(default_model_id="provider/model")
        ),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )


@pytest.mark.anyio
async def test_factory_composes_one_native_recorded_runtime(tmp_path: Path) -> None:
    factories = _Factories()
    state = _state()
    activation = RunActivation(
        file_policy=CurrentFilePolicy(
            instance_id=InstanceId("recorded-runtime-factory"),
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(state.record,)),
        ),
        goal_signature=state.record.goal_signature,
        run=state.runs[0],
        attempt=AttemptOrdinal(1),
        settings=state.runs[0].configuration.settings,
    )
    filesystem = build_context_filesystem_projection(
        user_namespace=FilesystemNamespace.TASK,
        user_owner_context_id=state.record.context_id,
        context_id=state.record.context_id,
        run_id=activation.run.invocation.run_id,
        roots=context_filesystem_roots(tmp_path, state.record.context_id),
        user_root=(
            context_filesystem_roots(tmp_path, state.record.context_id)
        ).workspace,
    )
    factory = RecordedLiveStepExecutionFactory(
        approval_grants=HostApprovalGrants(),
        settlement_timeout_seconds=5.0,
        access=_Access(state),
        input_provider_factory=factories.step_input,
        process_factory=factories.sandbox,
        syscall_executor_factory=factories.executor,
        configurations=_Queries(),
        clock=lambda: OccurredAt(1.0),
        step_runtime_preparation_factory=factories.preparation,
        decision_operation_timeout_seconds=60.0,
        compute_operation_timeout_seconds=60.0,
        compute_stop_grace_seconds=5.0,
    )

    runtime = factory(
        instance_root=tmp_path,
        filesystem=filesystem,
        activation=activation,
    )
    await runtime.close()

    assert isinstance(runtime, LiveAgentStepExecution)
    assert factories.process.closed is True
    assert factories.process.values is not None
    assert factories.execution_context_builder is factories.executor_instance
    assert all(call[3] is filesystem for call in factories.calls)
