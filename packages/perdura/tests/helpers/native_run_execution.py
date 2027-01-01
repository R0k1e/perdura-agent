"""Shared Context scheduling over real Context writers and native inference."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from time import time

from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.app.code_run_submission import record_inference_end
from perdura.infra.inbox.scheduler import (
    CodeRunRuntimeFactory,
    ContextScheduler,
    ExecuteCodeRun,
    ExecuteContextInference,
    ExecutionConfigurations,
    ExecutionContexts,
    SettleCodeRunCallback,
)
from perdura.infra.runtime.context_observer_supervisor import (
    OBSERVER_RESTART_POLICY,
    ObserverRestartPolicy,
)
from perdura.infra.runtime.sandbox.code_run_protocol import CodeRunLoopBlock
from perdura.infra.runtime.sandbox.process_ipc import CallPlace, TellTaskFailure
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.kernel.config import ExecutionConfig, ResidencyConfig
from perdura.kernel.context.code_run_primitives import CodeRunStopPoint
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceExecution,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import INFERENCE
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.kernel.syscall.interrupted_operation_recovery import (
    InterruptedOperationRecovery,
)
from perdura.primitive.identities import ContextId, OccurredAt, OperationId

NATIVE_EXECUTION_CONFIG = ExecutionConfig(runtime_operation_timeout_seconds=2)


def _now() -> OccurredAt:
    return OccurredAt(time())


class NativeExecutionConfigurationChecks:
    def __init__(self, contexts: ExecutionContexts, owner: ContextId) -> None:
        self.contexts = contexts
        self.owner = owner

    async def require_context_access(self, context_id: ContextId) -> None:
        if context_id != self.owner:
            raise ValueError("Unexpected Context execution owner")
        state = await self.contexts.now(context_id)
        if state.record.lifecycle is not ContextLifecycle.OPEN:
            raise PermissionError("Context is closed to new execution")

    async def prepare_configuration(self, configuration: ResolvedContext) -> None:
        """This fixture's runtime loads no Plugin package."""

    async def runtime_file_policy(self, state: ContextNow) -> CurrentFilePolicy:
        if state.record.context_id != self.owner:
            raise PermissionError("The execution fixture owns another Context")
        current = await self.contexts.now(self.owner)
        if current.record != state.record:
            raise ContextCommandRefused(
                "Context changed while freezing File permissions"
            )
        records = [current.record]
        while records[0].parent_context_id is not None:
            parent = await self.contexts.now(records[0].parent_context_id)
            records.insert(0, parent.record)
        return CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=state.record.context_id,
            goal_epoch=state.record.permission_goal_epoch,
            lineage=ContextLineage(
                nodes=tuple(records), workspace_grants=current.workspace_grants
            ),
        )

    async def runtime_file_authority(
        self, context_id: ContextId
    ) -> tuple[ContextNow, CurrentFilePolicy]:
        state = await self.contexts.now(context_id)
        return state, await self.runtime_file_policy(state)

    async def inference_execution(
        self, context_id: ContextId, inference_id: OperationId
    ) -> InferenceExecution:
        """The fixture's Inferences run under the Context's current lineage."""

        admission = await self.contexts.read(
            context_id, lambda rows: rows.get(INFERENCE, str(inference_id))
        )
        if admission is None:
            raise LookupError("Inference does not belong to this Context")
        _now, policy = await self.runtime_file_authority(context_id)
        return InferenceExecution(
            admission=admission, configuration=resolve_context(policy.lineage)
        )


SimpleCodeExecutor = Callable[
    [CodeRunSubmission, CodeRunClaim], Awaitable[CodeRunSettlement]
]


class CallbackCodeRuns:
    """A resident code runtime whose CodeRuns one test callback settles."""

    def __init__(self, execute: SimpleCodeExecutor) -> None:
        self._execute = execute
        self.cancelled: list[CodeRunClaim] = []
        self.accepts_code = True

    async def __call__(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        settle: SettleCodeRunCallback,
    ) -> CodeRunSettlement:
        settlement = await self._execute(submission, claim)
        await settle(settlement)
        return settlement

    def bind_code_handlers(
        self, place: CallPlace, tell_task_failure: TellTaskFailure
    ) -> None:
        """This runtime makes no calls and starts no tasks."""

    async def cancel(self, claim: CodeRunClaim) -> bool:
        self.cancelled.append(claim)
        return True

    def stop_points(self) -> dict[str, CodeRunStopPoint]:
        return {}

    def loop_block(self) -> CodeRunLoopBlock | None:
        return None

    async def is_current(self, state: ContextNow) -> bool:
        del state
        return True

    async def memory_bytes(self) -> int:
        return 0

    async def reconcile_sessions(self) -> None:
        return None


def build_native_scheduler(
    contexts: ExecutionContexts,
    instance_root: Path,
    *,
    owner: ContextId,
    clock: Callable[[], OccurredAt] = _now,
    generation_keep: int = 3,
    max_resident_tasks: int = 16,
    configurations: ExecutionConfigurations | None = None,
    execution_config: ExecutionConfig = NATIVE_EXECUTION_CONFIG,
    diagnostics: RuntimeDiagnosticSink | None = None,
    restart_policy: ObserverRestartPolicy = OBSERVER_RESTART_POLICY,
    operation_recovery: InterruptedOperationRecovery | None = None,
    execute_code: SimpleCodeExecutor | None = None,
    execute_inference: ExecuteContextInference | None = None,
    code_runtime_factory: CodeRunRuntimeFactory | None = None,
) -> ContextScheduler:
    async def finish_inference(
        _context_id: ContextId, execution: InferenceExecution
    ) -> None:
        origin = execution.admission.origin
        await record_inference_end(
            contexts,
            context_id=owner,
            inference_id=origin.operation_id,
            goal_revision=await contexts.read(owner, goal_revision),
            completion=ModelCompletion(usage=UsageMetrics(), finish_reason="stop"),
            inference_origin=origin,
            occurred_at=clock(),
            admission_deadline=create_local_deadline(5),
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

    return ContextScheduler(
        contexts=contexts,
        configurations=NativeExecutionConfigurationChecks(contexts, owner)
        if configurations is None
        else configurations,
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
        execute_inference=finish_inference
        if execute_inference is None
        else execute_inference,
        **(
            {}
            if operation_recovery is None
            else {"operation_recovery": operation_recovery}
        ),
    )
