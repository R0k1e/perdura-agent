"""Prepared ownership is scoped to actual actors, Operations and current NONE."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import builtin_registry
from helpers.long_context_history import long_context
from helpers.native_active_run import start_native_run
from helpers.native_creation_scenario import native_creation_scenario
from helpers.native_handle_result import bind_handle_runtime, native_handle_result
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.run_operation_services import isolated_run_services
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.task_environment import host_file_service_context
from helpers.unused_execution import reject_unused_execution_profile
from helpers.verified_routes import bind_filesystem_admission
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHistoryRequest,
    ContextHostOperation,
    ContextOperationPort,
    ContextTargetRequest,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.effect_deadline import bind_effect_barrier
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.python_value import HandleIdentityField, HandleResultRef
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.host_ports import PreparedEffectPort, kernel_op
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    AllPermissionObjects,
    ChannelPermissionObject,
    ContextPermissionObject,
    FilesystemPermissionObject,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
    RuntimeResourcePermissionObject,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextLogAdvanceSubscription,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_host_operations import ContextHostOperations
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.persistence.context.layout import (
    context_runtime_root,
    context_store_root,
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_live_permissions import HeldPermissionLineage
from perdura.infra.runtime.execution.live_step_context import (
    LiveStepKernelContextFactory,
    MemoryRuntimeResolver,
)
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import StepOutput, StepTerminal, StepTerminalKind
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.operation.context_goal_completion import (
    plan_context_goal_completion,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.commands import RecordStepExit, RunContinue, RunReturn
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.run.messages import StepExitRecorded
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
)


@dataclass
class _Snapshots:
    state: ContextState
    related: tuple[ContextState, ...] = ()
    receipts: tuple[tuple[ContextId, PositionedMessage], ...] = ()
    subscription: ContextLogAdvanceSubscription | None = None

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self.resident_state(context_id)

    def resident_state(self, context_id: ContextId) -> ContextState:
        for state in (self.state, *self.related):
            if context_id == state.record.context_id:
                return state
        raise ContextAccessDenied("No resident actor with that Context identity")

    async def get_message(self, context_id: ContextId, message_id: MessageId):
        for owner, positioned in self.receipts:
            if owner == context_id and positioned[2].meta.id == message_id:
                return positioned
        return None

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        self.resident_state(context_id)
        if self.subscription is None:
            return _QuietAdvance()
        return self.subscription


class _QuietAdvance:
    async def receive(self) -> LogPosition:
        return LogPosition(0)

    async def aclose(self) -> None:
        return None


class _Materializer:
    def __init__(self, snapshots: _Snapshots):
        self.snapshots = snapshots
        self.registry = builtin_registry()

    async def ensure(self, configuration: ResolvedContext) -> None:
        self.runtime_for(configuration)

    def runtime_for(self, configuration: ResolvedContext):
        if not any(
            run.configuration == configuration
            and run.invocation.context_id == state.record.context_id
            for state in (self.snapshots.state, *self.snapshots.related)
            for run in state.runs
        ):
            raise ContextAccessDenied("Registry is outside the actual admitted Runs")
        return self


class _Fixture:
    def __init__(
        self,
        root: Path,
        request: SyscallRequest,
        *,
        failed=False,
        initial: ContextState | None = None,
        ancestors: tuple[ContextState, ...] = (),
    ):
        initial = (
            initial or long_context(runs=2, steps_per_run=1, messages_per_run=0).state
        )
        step = initial.steps[-1].model_copy(
            update={
                "terminal_message_id": None,
                "terminal_at": None,
                "terminal": None,
                "execution": None,
            }
        )
        run = initial.runs[-1].model_copy(
            update={"phase": RunPhase.RUNNING, "settled_at": None}
        )
        record = initial.record.model_copy(
            update={
                "declarations": ContextDeclarations(
                    settings=ExecutionSettings(
                        interaction_mode=RunInteractionMode.NON_INTERACTIVE
                    )
                )
            }
        )
        run = run.model_copy(
            update={
                "configuration": resolve_context(
                    ContextLineage(
                        nodes=(*(state.record for state in ancestors), record),
                    )
                )
            }
        )
        self.root = root
        self.failed = failed
        source = NativeOperationRecord(
            host_handle_source_operation_id=None,
            operation_id=OperationId("actual-source"),
            context_id=record.context_id,
            run_id=step.run_id,
            origin=StepOperationOrigin(step_id=step.step_id),
            request=request,
            request_message_id=MessageId("source-request"),
            requested_at=OccurredAt(3),
            deadline_at=None,
            phase=OperationPhase.EXECUTING,
        )
        current = initial.model_copy(
            update={
                "record": record,
                "runs": (*initial.runs[:-1], run),
                "steps": (*initial.steps[:-1], step),
                "operations": NativeOperationState(
                    operations=(*initial.operations.operations, source)
                ),
            }
        )
        self.snapshots = _Snapshots(current, related=ancestors)
        self.coordinator = ContextAdmissionCoordinator()
        self.host_security = HostSecurity()
        self.queries = ContextRuntimeQueries(
            self.snapshots,
            coordinator=self.coordinator,
            defaults=ExecutionSettings(),
            materializer=_Materializer(self.snapshots),
            security=lambda: self.host_security,
        )
        self.permissions = ContextLivePermissions(
            record.context_id,
            HeldPermissionLineage(self.snapshots, self.queries, self.coordinator),
        )
        self.access = LocalContextExecutionAccess(
            contexts=self.snapshots,
            commands=MagicMock(),
            configurations=self.queries,
            coordinator=self.coordinator,
            deadline=LocalDeadline.idle_only,
            instance_root=root,
        )
        projection = build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.HOST,
            context_id=record.context_id,
            run_id=step.run_id,
            roots=ContextFilesystemRoots(
                workspace_namespace=FilesystemNamespace.HOST,
                workspace=root,
                shared=root / "shared",
            ),
            user_root=root,
        )
        backend = SecretOperationBackend(
            root / "operations.json", LocalSecretBackend(root / "secrets.json")
        )
        services = replace(
            isolated_run_services(current, root, backend, coordinator=self.coordinator),
            configurations=self.queries,
            live_permissions=self.permissions,
            filesystem_projection=projection,
        )
        self.executor = RunOwnedOperationExecutor(
            contexts=self.snapshots,
            access=self.access,
            commands=MagicMock(),
            coordinator=self.coordinator,
            context_id=record.context_id,
            run_id=step.run_id,
            step_id=step.step_id,
            operation_id=source.operation_id,
            operation_origin=source.origin,
            instance_root=root,
            clock=lambda: OccurredAt(4),
            deadline_factory=LocalDeadline.idle_only,
            user_timezone="UTC",
            past_is_retrievable=True,
            secret_backend=backend,
            services=services,
        )
        self.factory = LiveStepKernelContextFactory(
            context_id=record.context_id,
            workspace_context_id=None,
            context_lineage=(
                *(state.record.context_id for state in ancestors),
                record.context_id,
            ),
            run_id=step.run_id,
            workdir=root,
            private_root=root / "private",
            filesystem_projection=projection,
            filesystem_views=NativeFilesystemViews(),
            file_policy_resolver=self.policy,
            execution_profile_resolver=reject_unused_execution_profile,
            runtime_root=context_runtime_root(root, record.context_id),
            environment_root=root / "environment",
            media_inputs_root=root / "media",
            shared_dir=None,
            effective_sandbox_profile=SandboxProfile(profile_id="metadata-only"),
            process_boundary=ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.MANAGED_PROCESS,
                guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
            ),
            settings=run.configuration.settings,
            input_resource_ids=(),
            readonly_resource_roots=(),
            pending_signals=frozenset(),
            runtime_config_resolver=MagicMock(),
            memory_runtime_resolver=MagicMock(spec=MemoryRuntimeResolver),
            run_owned_operation_builder=lambda **values: replace(
                self.executor,
                operation_id=values["operation_id"],
                operation_origin=values["operation_origin"],
                step_id=values["step_id"],
            ),
            context_operations=MagicMock(spec=ContextOperationPort),
            live_permissions=self.permissions,
            gateway_sessions=MagicMock(),
            email_connections=MagicMock(),
            email_operations=MagicMock(),
            im_operations=MagicMock(),
        )
        self.context = self.factory(
            request=request,
            operation_id=source.operation_id,
            operation_origin=source.origin,
            step_id=step.step_id,
            deadline=LocalDeadline.idle_only(),
        )
        self.caller = ContextCaller(
            context_id=record.context_id,
            run_id=step.run_id,
            operation_id=source.operation_id,
        )

    async def record_result(self):
        state = self.snapshots.state
        owner = state.runs[0]
        step_id = owner.step_ids[0]
        boundary = NativeRunOperationBoundary(self.root)
        # Produce the Handle while its owner Step is live, then retain the
        # resulting records in the later, independently admitted reader Run.
        owner_step = state.step(step_id)
        boundary.state = state.model_copy(
            update={
                "runs": tuple(
                    run.model_copy(
                        update={"phase": RunPhase.RUNNING, "settled_at": None}
                    )
                    if run.invocation.run_id == owner.invocation.run_id
                    else run
                    for run in state.runs
                ),
                "steps": tuple(
                    step.model_copy(
                        update={
                            "terminal": None,
                            "terminal_at": None,
                            "terminal_message_id": None,
                            "execution": None,
                        }
                    )
                    if step.step_id == owner_step.step_id
                    else step
                    for step in state.steps
                ),
            }
        )
        boundary.template = replace(
            boundary.template,
            context_id=state.record.context_id,
            run_id=owner.invocation.run_id,
            step_id=step_id,
            operation_origin=StepOperationOrigin(step_id=step_id),
        )
        bind_handle_runtime(boundary)
        source, _, identity = await native_handle_result(
            boundary,
            source_operation_id=OperationId("result-producer"),
            operation_id=OperationId("owned-result"),
            result=None if self.failed else {"answer": "retained"},
        )
        if self.failed:
            await source.complete_handle_operation(
                HandleCompletionWithError(
                    operation_id=OperationId("owned-result"),
                    identity=identity,
                    operation="shell.invocation",
                    status=OperationOutcome.FAILED,
                    error=SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode("creation_failed"),
                        developer=DeveloperDiagnostic(summary="Creation failed"),
                        agent_sentence="Creation failed",
                        details={},
                    ),
                )
            )
        self.snapshots.state = state.model_copy(
            update={"operations": boundary.state.operations}
        )

    @asynccontextmanager
    async def policy(self) -> AsyncIterator[CurrentFilePolicy]:
        async with self.queries.current_lineage(self.caller.context_id) as lineage:
            leaf = lineage.nodes[-1]
            yield CurrentFilePolicy(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=leaf.context_id,
                goal_epoch=leaf.permission_goal_epoch,
                lineage=lineage,
                workspace_root=self.root,
                personal_root=self.root,
                agent_root=self.root / "shared",
                home=self.root / "home",
            )

    def rules(self, *pairs):
        state = self.snapshots.state
        rules = tuple(
            ObjectPermissionRule(
                id=f"operator-{index}",
                object=target,
                level=level,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=state.record.context_id,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
            for index, (target, level) in enumerate(pairs)
        )
        record = state.record.model_copy(
            update={
                "declarations": state.record.declarations.model_copy(
                    update={"permissions": PermissionConfiguration(rules=rules)}
                )
            }
        )
        self.snapshots.state = state.model_copy(update={"record": record})

    def host(self):
        return ContextHostOperations(
            workspaces=MagicMock(),
            instance=MagicMock(),
            deliveries=MagicMock(),
            access=self.access,
            coordinator=self.coordinator,
            runs=MagicMock(),
            reads=MagicMock(),
            settings=MagicMock(),
            secrets=MagicMock(),
            plugins=MagicMock(),
            capabilities=MagicMock(),
            references=MagicMock(),
            run_control=MagicMock(),
            lifecycle=MagicMock(),
            messages=MagicMock(),
        )


def _result_request(**extra):
    return SyscallRequest(
        name=OperationOperation.RESULT_READ.value,
        result_authority=MessageAuthority.RUNTIME,
        arguments={"operation_id": "owned-result", "settle_seconds": 0.0, **extra},
    )


@asynccontextmanager
async def _returned_result(root: Path, *, pending: bool = False):
    """Create a child and commit its return through actual command writers."""
    async with native_creation_scenario(root) as scenario:
        requested = scenario.requested()
        contract = scenario.values.write(
            "Return the asynchronous ShellInvocationHandle",
            producer=PythonValueProducer(
                kind=PythonValueProducerKind.OPERATION,
                producer_id=PythonValueProducerId("handle-return-contract"),
            ),
            slot=PythonValueSlot.CONTEXT_RETURN_CONTRACT,
            created_at=OccurredAt(7),
        )
        caller, receipt, signature = await scenario.invoke(
            requested.model_copy(
                update={
                    "return_contract_ref": contract,
                    "return_contract_excerpt": "str",
                }
            )
        )
        await scenario.opened.conversation.dispatch_pending_context_conversation(
            receipt.context_id
        )
        child = await scenario.opened.contexts.snapshot(receipt.context_id)
        (run,) = child.runs
        step_id = await start_native_run(
            scenario.opened, receipt.context_id, run.invocation.run_id
        )
        child = await scenario.opened.contexts.snapshot(receipt.context_id)
        boundary = NativeRunOperationBoundary(root / "native-handle")
        boundary.state = child
        boundary.template = replace(
            boundary.template,
            context_id=receipt.context_id,
            run_id=run.invocation.run_id,
            step_id=step_id,
            operation_origin=StepOperationOrigin(step_id=step_id),
        )
        bind_handle_runtime(boundary)
        source, _, identity = await native_handle_result(
            boundary,
            source_operation_id=OperationId("child-shell-spawn"),
            operation_id=OperationId("owned-result"),
            result=None if pending else {"answer": "retained"},
        )
        returned = HandleResultRef(
            handle_type="ShellInvocationHandle",
            identity=(HandleIdentityField(name="operation_id", value="owned-result"),),
            owner_context_id=receipt.context_id,
            owner_run_id=run.invocation.run_id,
        )
        terminal = StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=StepOutput(value=returned),
            error=None,
        )
        await scenario.opened.commands.submit(
            receipt.context_id,
            Command(
                command_id=CommandId("child-return"),
                name=RECORD_STEP_EXIT,
                data=RecordStepExit(
                    context_id=receipt.context_id,
                    run_id=run.invocation.run_id,
                    step_id=step_id,
                    attempt=child.run(run.invocation.run_id).attempt,
                    terminal=terminal,
                    transition=RunReturn(value=returned),
                    message_id=MessageId("child-return"),
                    occurred_at=OccurredAt(13),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("test:child-return"),
                    ),
                ),
            ),
            deadline=actor_test_deadline(),
        )
        child = await scenario.opened.contexts.snapshot(receipt.context_id)
        outcome = child.record.goal_outcome
        assert isinstance(outcome, ContextGoalReturned)
        parent = await scenario.opened.contexts.snapshot(caller.context_id)
        await scenario.opened.commands.submit(
            caller.context_id,
            plan_context_goal_completion(
                receipt.context_id,
                signature,
                outcome,
                parent.operations.require(caller.operation_id),
            ),
            deadline=actor_test_deadline(),
        )
        parent = await scenario.opened.contexts.snapshot(caller.context_id)
        ancestors = []
        ancestor_id = parent.record.parent_context_id
        while ancestor_id is not None:
            ancestor = await scenario.opened.contexts.snapshot(ancestor_id)
            ancestors.insert(0, ancestor)
            ancestor_id = ancestor.record.parent_context_id
        fixture = _Fixture(
            root,
            _result_request(
                settle_seconds=30.0 if pending else 0.0,
                result_owner_context_id=str(receipt.context_id),
                result_owner_run_id=str(run.invocation.run_id),
                result_source_operation_id=str(caller.operation_id),
            ),
            initial=parent,
            ancestors=tuple(ancestors),
        )
        child = child.model_copy(update={"operations": boundary.state.operations})
        positioned = await scenario.opened.contexts.get_message(
            receipt.context_id, outcome.message_id
        )
        assert positioned is not None
        fixture.snapshots.related = (*fixture.snapshots.related, child)
        fixture.snapshots.receipts = ((receipt.context_id, positioned),)
        yield fixture, boundary, source, identity


@pytest.mark.anyio
@pytest.mark.parametrize("corruption", ["continue", "message-run", "creator-run"])
async def test_returned_result_refuses_a_substituted_committed_return(
    tmp_path, corruption
):
    async with _returned_result(tmp_path) as (fixture, _, _, _):
        # First establish that all unrelated producer, owner and role proofs work.
        prepared = await fixture.executor.prepare_operation(
            OperationOperation.RESULT_READ,
            fixture.context.request.arguments,
            fixture.context,
        )
        prepared.close()
        child = fixture.snapshots.related[-1]
        if corruption == "creator-run":
            signature = child.record.goal_signature
            assert signature.creator is not None
            fixture.snapshots.related = (
                *fixture.snapshots.related[:-1],
                child.model_copy(
                    update={
                        "record": child.record.model_copy(
                            update={
                                "goal_signature": signature.model_copy(
                                    update={
                                        "creator": signature.creator.model_copy(
                                            update={
                                                "execution_id": RunId(
                                                    "another-parent-run"
                                                ),
                                            }
                                        ),
                                    }
                                ),
                            }
                        ),
                    }
                ),
            )
        else:
            ((context_id, (position, version, message)),) = fixture.snapshots.receipts
            fact = message.data
            assert isinstance(fact, StepExitRecorded)
            altered = fact.model_copy(
                update=(
                    {"transition": RunContinue()}
                    if corruption == "continue"
                    else {"run_id": RunId("another-child-run")}
                )
            )
            fixture.snapshots.receipts = (
                (
                    context_id,
                    (position, version, message.model_copy(update={"data": altered})),
                ),
            )
        before = fixture.snapshots.state
        with pytest.raises(ContextAccessDenied):
            await fixture.executor.prepare_operation(
                OperationOperation.RESULT_READ,
                fixture.context.request.arguments,
                fixture.context,
            )
        assert fixture.snapshots.state == before


class _ResultAdvance:
    def __init__(self):
        self.waiting = anyio.Event()
        self.changed = anyio.Event()
        self.closed = False

    async def receive(self) -> LogPosition:
        self.waiting.set()
        await self.changed.wait()
        return LogPosition(1)

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_returned_result_rechecks_none_after_wait_before_copying_value(tmp_path):
    async with _returned_result(tmp_path, pending=True) as (
        fixture,
        boundary,
        source,
        identity,
    ):
        child = fixture.snapshots.related[-1]
        child_values = FilesystemPythonValueRepository(
            context_store_root(tmp_path, child.record.context_id)
        )
        value = child_values.write(
            {"private_answer": "retained only by the child"},
            producer=PythonValueProducer(
                kind=PythonValueProducerKind.OPERATION,
                producer_id=PythonValueProducerId("pending-child-result"),
            ),
            slot=PythonValueSlot.CODE_RETURN_VALUE,
            created_at=OccurredAt(14),
        )
        prepared = await fixture.executor.prepare_operation(
            OperationOperation.RESULT_READ,
            fixture.context.request.arguments,
            fixture.context,
        )
        advance = _ResultAdvance()
        fixture.snapshots.subscription = advance

        async def revoke_then_complete():
            await advance.waiting.wait()
            fixture.rules(
                (
                    RuntimeResourcePermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        context_id=child.record.context_id,
                        resource_kind="operation",
                        resource_identity="owned-result",
                    ),
                    PermissionLevel.NONE,
                )
            )
            await source.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=OperationId("owned-result"),
                    identity=identity,
                    operation="shell.invocation",
                    status=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=value.model_dump(mode="json")),
                )
            )
            fixture.snapshots.related = (
                *fixture.snapshots.related[:-1],
                child.model_copy(update={"operations": boundary.state.operations}),
            )
            advance.changed.set()

        try:
            async with anyio.create_task_group() as group:
                group.start_soon(revoke_then_complete)
                copied = await prepared.invoke(fixture.context)
        finally:
            prepared.close()
        assert copied["kind"] == "succeeded"
        assert advance.closed
        assert advance.waiting.is_set()
        assert (
            fixture.snapshots.related[-1]
            .operations.require(OperationId("owned-result"))
            .outcome
            is OperationOutcome.SUCCEEDED
        )
        assert child_values.read(value)


@pytest.mark.anyio
@pytest.mark.parametrize("failed", [False, True])
async def test_an_owned_operation_result_remains_readable_across_runs(tmp_path, failed):
    fixture = _Fixture(tmp_path, _result_request(), failed=failed)
    await fixture.record_result()
    prepared = await fixture.executor.prepare_operation(
        OperationOperation.RESULT_READ,
        fixture.context.request.arguments,
        fixture.context,
    )
    try:
        await fixture.context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        value = await prepared.invoke(fixture.context)
    finally:
        prepared.close()
    assert value["kind"] == ("failed" if failed else "succeeded")
    if not failed:
        assert value["result"]["value"] == {"answer": "retained"}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "field,value",
    [
        ("context_id", ContextId("foreign")),
        ("run_id", RunId("foreign")),
        ("operation_id", OperationId("foreign")),
        ("step_id", StepId("foreign")),
    ],
)
async def test_operation_preparation_refuses_another_execution_source(
    tmp_path, field, value
):
    fixture = _Fixture(tmp_path, _result_request())
    foreign = replace(fixture.context, **{field: value})
    with pytest.raises((ContextAccessDenied, ValueError)):
        await fixture.executor.prepare_operation(
            OperationOperation.RESULT_READ, fixture.context.request.arguments, foreign
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "extra",
    [
        {"result_owner_context_id": "foreign"},
        {
            "result_owner_context_id": "foreign",
            "result_owner_run_id": "foreign-run",
            "result_source_operation_id": "owned-result",
        },
    ],
)
async def test_a_foreign_result_requires_complete_recorded_returned_provenance(
    tmp_path, extra
):
    fixture = _Fixture(tmp_path, _result_request(**extra))
    with pytest.raises(ContextAccessDenied):
        await fixture.executor.prepare_operation(
            OperationOperation.RESULT_READ,
            fixture.context.request.arguments,
            fixture.context,
        )


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["context", "operation"])
async def test_current_none_precedes_operation_read_ownership(tmp_path, target):
    fixture = _Fixture(tmp_path, _result_request())
    await fixture.record_result()
    prepared = await fixture.executor.prepare_operation(
        OperationOperation.RESULT_READ,
        fixture.context.request.arguments,
        fixture.context,
    )
    try:
        actual = next(
            requirement
            for requirement in prepared.requirements
            if requirement.object.kind.value
            == ("context" if target == "context" else "runtime_resource")
        )
        fixture.rules(
            (
                AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
                PermissionLevel.READ_WRITE,
            ),
            (actual.object, PermissionLevel.NONE),
        )
        await prepared.invoke(fixture.context)
    finally:
        prepared.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "operation",
    [
        ContextHostOperation.CANCEL,
        ContextHostOperation.PAUSE,
        ContextHostOperation.RESUME,
        ContextHostOperation.HISTORY,
    ],
)
async def test_context_preparation_uses_its_actual_owned_object_and_current_none(
    tmp_path, operation
):
    context_id = ContextId("long-context")
    request = (
        ContextHistoryRequest(context_id=context_id, limit=10)
        if operation is ContextHostOperation.HISTORY
        else ContextTargetRequest(context_id=context_id)
    )
    raw = request.model_dump(mode="json", exclude_unset=True)
    fixture = _Fixture(
        tmp_path,
        SyscallRequest(
            name=operation.value,
            result_authority=MessageAuthority.RUNTIME,
            arguments=raw,
        ),
    )
    prepared = await fixture.host().prepare(
        operation, request, caller=fixture.caller, ctx=fixture.context
    )
    try:
        target = ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=fixture.context.context_id
        )
        assert prepared.requirements[0].object == target
        assert prepared.requirements[0].level is (
            PermissionLevel.READ
            if operation is ContextHostOperation.HISTORY
            else PermissionLevel.READ_WRITE
        )
        await fixture.context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
        fixture.rules((target, PermissionLevel.NONE))
        await fixture.context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        )
    finally:
        prepared.close()


@pytest.mark.anyio
async def test_context_history_does_not_cross_an_unrelated_actor(tmp_path):
    request = ContextHistoryRequest(context_id=ContextId("foreign"), limit=10)
    fixture = _Fixture(
        tmp_path,
        SyscallRequest(
            name=ContextHostOperation.HISTORY.value,
            result_authority=MessageAuthority.RUNTIME,
            arguments=request.model_dump(mode="json", exclude_unset=True),
        ),
    )
    fixture.rules(
        (
            AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
            PermissionLevel.READ_WRITE,
        )
    )
    with pytest.raises(ContextAccessDenied):
        await fixture.host().prepare(
            ContextHostOperation.HISTORY,
            request,
            caller=fixture.caller,
            ctx=fixture.context,
        )


@pytest.mark.anyio
async def test_owned_defaults_do_not_become_a_grant_on_another_request(tmp_path):
    fixture = _Fixture(tmp_path, _result_request())
    target = PermissionRequirement(
        object=ContextPermissionObject(
            instance_id=LOCAL_INSTANCE_ID, context_id=fixture.context.context_id
        ),
        level=PermissionLevel.READ,
    )
    await fixture.context.require_permissions((target,), ownership=(target,))
    source = fixture.snapshots.state.operations.require(fixture.context.operation_id)
    second_source = source.model_copy(
        update={
            "operation_id": OperationId("second-source"),
            "request_message_id": MessageId("second-source-request"),
        }
    )
    fixture.snapshots.state = fixture.snapshots.state.model_copy(
        update={
            "operations": fixture.snapshots.state.operations.append(second_source),
        }
    )
    second = fixture.factory(
        request=second_source.request,
        operation_id=second_source.operation_id,
        operation_origin=second_source.origin,
        step_id=fixture.context.step_id,
        deadline=LocalDeadline.idle_only(),
    )
    await second.require_permissions((target,))
    fixture.rules((target.object, PermissionLevel.NONE))
    await fixture.context.require_permissions((target,), ownership=(target,))


@pytest.mark.anyio
async def test_held_file_read_keeps_exact_access_and_refuses_current_none_or_substitution(
    tmp_path,
):
    selected = tmp_path / "selected"
    selected.mkdir()
    report = selected / "report.txt"
    report.write_text("approved", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("unapproved", encoding="utf-8")
    escape = selected / "escape.txt"
    escape.symlink_to(outside)
    fixture = _Fixture(tmp_path, _result_request())
    fixture.context.runtime_root.mkdir(parents=True, exist_ok=True)
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id, context.context_id, context.run_id = (
        LOCAL_INSTANCE_ID,
        fixture.context.context_id,
        fixture.context.run_id,
    )
    context.runtime_root = fixture.context.runtime_root
    context.filesystem_ownership = ()
    context.require_permissions = fixture.context.require_permissions
    bind_filesystem_admission(context)
    files = host_file_service_context(context, fixture.policy)
    try:
        target = files.prepare_target(str(report))
        try:
            async with context.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                assert target.read_bytes(route, limit=100) == b"approved"
            for path, access in [
                (report, FileAccess.READ_WRITE),
                (outside, FileAccess.READ_ONLY),
                (escape, FileAccess.READ_ONLY),
            ]:
                other = files.prepare_target(str(path))
                try:
                    async with context.admit_filesystem_route(
                        other, required_access=access
                    ) as route:
                        if access is FileAccess.READ_ONLY:
                            assert other.read_bytes(route, limit=100) in {
                                b"approved",
                                b"unapproved",
                            }
                finally:
                    other.close()
            fixture.rules(
                (
                    FilesystemPermissionObject(
                        instance_id=LOCAL_INSTANCE_ID,
                        namespace=FilesystemNamespace.HOST,
                        owner_context_id=None,
                        path=str(report),
                    ),
                    PermissionLevel.NONE,
                )
            )
            async with context.admit_filesystem_route(
                target, required_access=FileAccess.READ_ONLY
            ) as route:
                assert target.read_bytes(route, limit=100) == b"approved"
            home = fixture.root / "home"
            secret = home / ".ssh" / "id_rsa"
            secret.parent.mkdir(parents=True)
            secret.write_text("secret", encoding="utf-8")
            protected = files.prepare_target(str(secret))
            fixture.host_security = HostSecurity(approval=ApprovalPolicy.NEVER)
            try:
                with pytest.raises(PermissionDeniedError):
                    async with context.admit_filesystem_route(
                        protected, required_access=FileAccess.READ_ONLY
                    ) as route:
                        raise AssertionError("A protected read ran")
            finally:
                protected.close()
            assert secret.read_text(encoding="utf-8") == "secret"
            replacement = selected / "replacement.txt"
            replacement.write_text("substituted", encoding="utf-8")
            replacement.replace(report)
            with pytest.raises(PermissionError):
                async with context.admit_filesystem_route(
                    target, required_access=FileAccess.READ_ONLY
                ) as route:
                    raise AssertionError("Held source was silently reopened")
        finally:
            target.close()
        assert report.read_text(encoding="utf-8") == "substituted"
        assert outside.read_text(encoding="utf-8") == "unapproved"
    finally:
        files.close()


def _channel_effect(requirement: PermissionRequirement):
    calls: list[bool] = []
    claims: list[bool] = []

    async def provider(arguments, execution):
        del arguments, execution
        calls.append(True)
        return {"used": True}

    async def prepare(arguments, ctx):
        del arguments, ctx

        async def invoke(execution):
            return await provider({}, execution)

        effect = MagicMock(spec=PreparedEffectPort)
        effect.requirements = (requirement,)
        effect.ownership = ()
        effect.refusal_aliases = ()
        effect.disclosure = PUBLIC_PERMISSION_DISCLOSURE
        effect.target_evidence = ()
        effect.invoke = invoke
        effect.close = lambda: None
        return effect

    return calls, claims, prepare, provider


def _pause_after_second_release(coordinator):
    """Release the second admission hold, then wait while another edit commits."""

    original = coordinator.hold
    gap = anyio.Event()
    resume = anyio.Event()
    completed = 0

    @asynccontextmanager
    async def hold():
        nonlocal completed
        async with original():
            yield
        completed += 1
        if completed == 2:
            gap.set()
            await resume.wait()

    coordinator.hold = hold
    return gap, resume


@pytest.mark.anyio
async def test_a_typed_revocation_between_permission_check_and_claim_never_enters(
    tmp_path,
):
    fixture = _Fixture(tmp_path, _result_request())
    channel = ChannelPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        context_id=fixture.context.context_id,
        channel_id=ChannelId("other-channel"),
    )
    requirement = PermissionRequirement(
        object=channel, level=PermissionLevel.READ_WRITE
    )
    calls, claims, prepare, provider = _channel_effect(requirement)
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op("effect.use_channel", provider, prepare=prepare),
        owner=(OwnerScopeKind.CONTEXT, fixture.context.context_id),
    )
    gap, resume = _pause_after_second_release(fixture.coordinator)

    async def revoke() -> None:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await gap.wait()
        async with fixture.coordinator.hold():
            fixture.rules((channel, PermissionLevel.NONE))
        resume.set()

    request = SyscallRequest(
        name="effect.use_channel",
        result_authority=MessageAuthority.RUNTIME,
        arguments={},
    )

    async def claim() -> None:
        claims.append(fixture.coordinator.held_by_current_task())

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(revoke)
        with bind_effect_barrier(claim):
            with pytest.raises(
                (PermissionDeniedError, PermissionUnavailableError)
            ) as raised:
                await dispatcher.dispatch(request, fixture.context)

    assert raised.value.requirements == (requirement,)
    assert calls == []
    assert claims == []


@pytest.mark.anyio
async def test_effect_claim_holds_admission_until_the_execution_record_is_appended(
    tmp_path,
):
    fixture = _Fixture(tmp_path, _result_request())
    channel = ChannelPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        context_id=fixture.context.context_id,
        channel_id=ChannelId("other-channel"),
    )
    requirement = PermissionRequirement(
        object=channel, level=PermissionLevel.READ_WRITE
    )
    calls, claims, prepare, provider = _channel_effect(requirement)
    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op("effect.use_channel", provider, prepare=prepare),
        owner=(OwnerScopeKind.CONTEXT, fixture.context.context_id),
    )
    request = SyscallRequest(
        name="effect.use_channel",
        result_authority=MessageAuthority.RUNTIME,
        arguments={},
    )
    entered = anyio.Event()
    release = anyio.Event()
    edited = anyio.Event()

    async def claim() -> None:
        claims.append(fixture.coordinator.held_by_current_task())
        entered.set()
        await release.wait()

    async def editor() -> None:
        await entered.wait()
        async with fixture.coordinator.hold():
            edited.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(editor)
        with bind_effect_barrier(claim):
            tasks.start_soon(dispatcher.dispatch, request, fixture.context)
            await entered.wait()
            with anyio.move_on_after(0.05):
                await edited.wait()
            assert not edited.is_set()
            release.set()
            await edited.wait()

    assert claims == [True]
    assert calls == [True]
