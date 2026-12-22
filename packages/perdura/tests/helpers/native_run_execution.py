"""Shared native Run execution composition over real Context writers and Python Actors."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from time import time

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneContext,
    AgentDefinition,
    TimezonePolicy,
)
from perdura.abi.notice.message_transform import AgentViewContext, AgentVisibleMessage
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.infra.persistence.context.layout import context_filesystem_roots
from perdura.infra.runtime.context_execution import (
    AdmitRunStep,
    CodeRunRuntimeFactory,
    ContextExecutionSupervisor,
    ExecuteCodeRun,
    ExecuteContextInference,
    ExecutionConfigurations,
    ExecutionContexts,
    RunCompletion,
    RunContinuationPlannerFactory,
    RunFilesystemResolver,
    RunProjectionFactory,
    RunRuntimeFactory,
    SettleCodeRunCallback,
)
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ObserverRestartPolicy,
)
from perdura.infra.runtime.run_opening_facts import FilesystemRunOpeningFacts
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.config import ResidencyConfig, StepExecutionConfig
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunSettlement,
    CodeRunStopPoint,
    CodeRunSubmission,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemProjection,
    build_context_filesystem_projection,
)
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.agent_prompt_segments import RetainedDefinitionSegment
from perdura.kernel.execution.capability_listing import RunBoundCapabilityListing
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.run.commands import StartStep
from perdura.kernel.run.continuation_planner import CurrentStateRunContinuationPlanner
from perdura.kernel.run.directive_builder import RetainedFrontForStep
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.interrupted_operation_recovery import (
    InterruptedOperationRecovery,
)
from perdura.primitive.identities import ContextId, OccurredAt, StepId

NATIVE_EXECUTION_CONFIG = StepExecutionConfig(runtime_operation_timeout_seconds=2)


def _now() -> OccurredAt:
    return OccurredAt(time())


class NativeExecutionConfigurationChecks:
    def __init__(self, contexts: ExecutionContexts, owner: ContextId) -> None:
        self.contexts = contexts
        self.owner = owner

    async def require_context_access(self, context_id: ContextId) -> None:
        if context_id != self.owner:
            raise ValueError("Unexpected Context execution owner")
        state = await self.contexts.snapshot(context_id)
        if state.record.lifecycle is not ContextLifecycle.OPEN:
            raise PermissionError("Context is closed to new execution")

    async def run_with_configuration(self, run: RunRecord) -> RunRecord:
        return run

    async def prepare_configuration(self, configuration: ResolvedContext) -> None:
        """This fixture's runtime loads no Plugin package."""

    async def runtime_file_policy(self, state: ContextState) -> CurrentFilePolicy:
        if state.record.context_id != self.owner:
            raise PermissionError("The execution fixture owns another Context")
        current = await self.contexts.snapshot(self.owner)
        if current.record != state.record:
            raise ContextCommandRefused(
                "Context changed while freezing File permissions"
            )
        records = [current.record]
        while records[0].parent_context_id is not None:
            parent = await self.contexts.snapshot(records[0].parent_context_id)
            records.insert(0, parent.record)
        return CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=tuple(records)),
        )

    async def runtime_file_authority(
        self, context_id: ContextId
    ) -> tuple[ContextState, CurrentFilePolicy]:
        state = await self.contexts.snapshot(context_id)
        return state, await self.runtime_file_policy(state)


class NativeExecutionProjection:
    def __init__(
        self, filesystems: list[ContextFilesystemProjection] | None = None
    ) -> None:
        self.guide_registry = MessageGuideContributionRegistry()
        self.filesystems = filesystems

    def definition(
        self, *, state: ContextState, step: StepProjection
    ) -> AgentDefinition:
        return AgentDefinition(base_instructions=("Execute the admitted request.",))

    def context(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> AgentViewContext:
        if self.filesystems is not None:
            self.filesystems.append(filesystem)
        return AgentViewContext(
            endpoint_authorities=state.communication.endpoint_authority_bindings(),
            viewer_endpoint_id=state.run(step.run_id).responsible_endpoint_id,
        )

    async def data_plane(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        filesystem: ContextFilesystemProjection,
        settings: ExecutionSettings,
    ) -> tuple[AgentDataPlane, DashboardAssemblyFacts]:
        return (
            AgentDataPlane(
                context=AgentDataPlaneContext(
                    context_id=state.record.context_id,
                    instructions=state.record.instructions,
                ),
                skills=(),
                timezone_policy=TimezonePolicy(),
            ),
            DashboardAssemblyFacts(
                work_items=(),
                skills=(),
                instruction_files=(),
                code_history=CodeHistoryState(),
            ),
        )

    def excluded_guide_owners(
        self, *, state: ContextState, step: StepProjection
    ) -> frozenset[str]:
        return frozenset()

    async def recall_message_memory(
        self,
        *,
        state: ContextState,
        step: StepProjection,
        messages: tuple[AgentVisibleMessage, ...],
    ) -> tuple[AgentVisibleMessage, ...]:
        return messages


def _projection(*, run: RunRecord) -> NativeExecutionProjection:
    return NativeExecutionProjection()


async def _retained_front(
    *, state: ContextState, step_id: StepId
) -> RetainedDefinitionSegment | None:
    raise AssertionError("These first-Step scenarios have no retained definition")


async def _capabilities(*, run: RunRecord) -> RunBoundCapabilityListing:
    return RunBoundCapabilityListing()


SimpleCodeExecutor = Callable[
    [CodeRunSubmission, CodeRunClaim], Awaitable[CodeRunSettlement]
]


class CallbackCodeRuns:
    """A resident code runtime whose CodeRuns one test callback settles."""

    def __init__(self, execute: SimpleCodeExecutor) -> None:
        self._execute = execute
        self.cancelled: list[CodeRunClaim] = []

    async def __call__(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        settle: SettleCodeRunCallback,
    ) -> CodeRunSettlement:
        settlement = await self._execute(submission, claim)
        await settle(settlement)
        return settlement

    async def cancel(self, claim: CodeRunClaim) -> None:
        self.cancelled.append(claim)

    def stop_points(self) -> dict[str, CodeRunStopPoint]:
        return {}

    async def is_current(self, state: ContextState) -> bool:
        del state
        return True

    async def close_sessions(self) -> None:
        return None


def build_native_execution_supervisor(
    contexts: ExecutionContexts,
    instance_root: Path,
    runtime_factory: RunRuntimeFactory,
    complete_run: RunCompletion,
    *,
    owner: ContextId,
    clock: Callable[[], OccurredAt] = _now,
    generation_keep: int = 3,
    max_resident_tasks: int = 16,
    configurations: ExecutionConfigurations | None = None,
    filesystem: RunFilesystemResolver | None = None,
    projection_factory: RunProjectionFactory = _projection,
    retained_front: RetainedFrontForStep = _retained_front,
    continuation_planner_factory: RunContinuationPlannerFactory | None = None,
    execution_config: StepExecutionConfig = NATIVE_EXECUTION_CONFIG,
    step_admission: AdmitRunStep | None = None,
    diagnostics: RuntimeDiagnosticSink | None = None,
    restart_policy: ObserverRestartPolicy = OBSERVER_RESTART_POLICY,
    operation_recovery: InterruptedOperationRecovery | None = None,
    execute_code: SimpleCodeExecutor | None = None,
    execute_inference: ExecuteContextInference | None = None,
    code_runtime_factory: CodeRunRuntimeFactory | None = None,
) -> ContextExecutionSupervisor:
    def planner(*, context_id: ContextId) -> CurrentStateRunContinuationPlanner:
        return CurrentStateRunContinuationPlanner(
            message_definitions=contexts.artifacts_for(context_id).message_definitions,
            retained_turn_window=RetainedTurnWindow.jumping(
                bound=2, ceiling=4, floor=0
            ),
            compactable_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
            context_budget_measured_factor=0.95,
            context_budget_estimated_factor=0.92,
            model_context_windows={},
            code_context_keep_steps=2,
            replay_retained_calls=True,
        )

    async def native_step_admission(
        command: Command,
        *,
        replan: Callable[[ContextState], StartStep] | None = None,
    ) -> AppendReceipt:
        if not isinstance(command.data, StartStep):
            raise TypeError("Native Step admission requires its committed StartStep")
        if replan is not None:
            receipt = await contexts.read_command_receipt(
                command.data.context_id, command.command_id
            )
            if receipt is None:
                state = await contexts.snapshot(command.data.context_id)
                command = command.model_copy(update={"data": replan(state)})
        return await contexts.submit(
            command.data.context_id, command, deadline=create_local_deadline(5)
        )

    async def selected_filesystem(*, run: RunRecord) -> ContextFilesystemProjection:
        context_id = run.invocation.context_id
        return build_context_filesystem_projection(
            context_id=context_id,
            run_id=run.invocation.run_id,
            roots=context_filesystem_roots(instance_root, context_id),
            user_root=(context_filesystem_roots(instance_root, context_id)).workspace,
            user_namespace=FilesystemNamespace.TASK,
            user_owner_context_id=context_id,
        )

    @asynccontextmanager
    async def callback_runtime(
        first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[ExecuteCodeRun]:
        if (
            execute_code is None
            or first_submission.context_id != owner
            or file_policy.context_id != owner
        ):
            raise ValueError("Test code executor does not belong to this Context")
        yield CallbackCodeRuns(execute_code)

    return ContextExecutionSupervisor(
        contexts=contexts,
        configurations=NativeExecutionConfigurationChecks(contexts, owner)
        if configurations is None
        else configurations,
        runtime_factory=runtime_factory,
        filesystem=selected_filesystem if filesystem is None else filesystem,
        projection_factory=projection_factory,
        continuation_planner_factory=(
            planner
            if continuation_planner_factory is None
            else continuation_planner_factory
        ),
        retained_front=retained_front,
        opening_facts=FilesystemRunOpeningFacts(capabilities=_capabilities),
        complete_run=complete_run,
        step_admission=native_step_admission
        if step_admission is None
        else step_admission,
        instance_root=instance_root,
        clock=clock,
        execution_config=execution_config,
        residency_config=ResidencyConfig(
            max_resident_tasks=max_resident_tasks,
            namespace_generation_keep=generation_keep,
        ),
        diagnostics=diagnostics,
        restart_policy=restart_policy,
        code_runtime_factory=(
            callback_runtime if execute_code is not None else code_runtime_factory
        ),
        execute_inference=execute_inference,
        **(
            {}
            if operation_recovery is None
            else {"operation_recovery": operation_recovery}
        ),
    )
