"""Prepared ownership is scoped to actual actors, Operations and current NONE."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.live_code_run import CODE_CLAIM, CODE_RUN
from helpers.live_step_contexts import live_step_contexts
from helpers.long_context_history import long_context
from helpers.native_filesystem_views import HeldViewLookup
from helpers.python_values import encoded_python_value
from helpers.run_operation_services import isolated_run_services
from helpers.task_environment import host_file_service_context
from helpers.unused_execution import reject_unused_execution_profile
from helpers.upgraded_history import upgraded_state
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
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.handle_work import (
    EffectDeparture,
    HandleWork,
    PreparedHandleWork,
)
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import (
    MessageAuthority,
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
)
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_live_permissions import HeldPermissionLineage
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimeResolver
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunSubmission,
    ContextInferenceOrigin,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import (
    ResolvedContext,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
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
        if configuration.lineage[-1].context_id not in {
            state.record.context_id
            for state in (self.snapshots.state, *self.snapshots.related)
        }:
            raise ContextAccessDenied("Registry is outside the admitted Contexts")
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
        initial = upgraded_state(
            initial or long_context(runs=2, steps_per_run=1, messages_per_run=0).state
        )
        record = initial.record.model_copy(
            update={
                "opened_message_id": MessageId("opened"),
                "declarations": ContextDeclarations(
                    settings=ExecutionSettings(
                        interaction_mode=RunInteractionMode.NON_INTERACTIVE
                    )
                ),
            }
        )
        self.root = root
        self.failed = failed
        source = NativeOperationRecord(
            host_handle_source_operation_id=None,
            operation_id=OperationId("actual-source"),
            context_id=record.context_id,
            run_id=None,
            origin=CodeRunOperationOrigin(claim_message_id=CODE_CLAIM),
            request=request,
            request_message_id=MessageId("source-request"),
            requested_at=OccurredAt(3),
            deadline_at=None,
            phase=OperationPhase.EXECUTING,
        )
        goal = initial.code_runs.goal_revision.value
        current = initial.model_copy(
            update={
                "record": record,
                "code_runs": initial.code_runs.model_copy(
                    update={
                        "pending": (
                            CodeRunSubmission(
                                code_run_id=CODE_RUN,
                                context_id=record.context_id,
                                canonical_code="pass",
                                inputs=CodeRuntimePreparation(
                                    args=encoded_python_value({})
                                ),
                                goal_revision=goal,
                                # Nobody can be asked for this unattended code.
                                inference_origin=ContextInferenceOrigin(
                                    operation_id=OperationId("inference"),
                                    input_message_id=MessageId("request"),
                                ),
                            ),
                        ),
                        "running": (
                            CodeRunClaim(
                                code_run_id=CODE_RUN,
                                context_id=record.context_id,
                                claim_id=CODE_CLAIM,
                                goal_revision=goal,
                            ),
                        ),
                    }
                ),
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
            run_id=None,
            roots=ContextFilesystemRoots(
                workspace_namespace=FilesystemNamespace.HOST,
                workspace=root,
                shared=root / "shared",
            ),
            user_root=root,
        )
        backend = SecretOperationBackend(LocalSecretBackend(root / "secrets.json"))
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
            origin_run_id=None,
            origin_step_id=None,
            operation_id=source.operation_id,
            operation_origin=source.origin,
            instance_root=root,
            clock=lambda: OccurredAt(4),
            deadline_factory=LocalDeadline.idle_only,
            user_timezone="UTC",
            secret_backend=backend,
            services=services,
        )
        self.factory = live_step_contexts(
            context_id=record.context_id,
            workspace_context_id=None,
            context_lineage=(
                *(state.record.context_id for state in ancestors),
                record.context_id,
            ),
            run_id=None,
            workdir=root,
            private_root=root / "private",
            filesystem_projection=projection,
            filesystem_views=HeldViewLookup(),
            file_policy_resolver=self.policy,
            execution_profile_resolver=reject_unused_execution_profile,
            runtime_root=context_runtime_root(root, record.context_id),
            environment_root=root / "environment",
            media_inputs_root=root / "media",
            shared_dir=None,
            effective_sandbox_profile=SandboxProfile(profile_id="metadata-only"),
            process_boundary_resolver=lambda: ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.MANAGED_PROCESS,
                guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
            ),
            settings=record.declarations.settings,
            pending_signals=frozenset(),
            runtime_config_resolver=MagicMock(),
            memory_runtime_resolver=MagicMock(spec=MemoryRuntimeResolver),
            run_owned_operation_builder=lambda **values: replace(
                self.executor,
                operation_id=values["operation_id"],
                operation_origin=values["operation_origin"],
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
            step_id=None,
            deadline=LocalDeadline.idle_only(),
        )
        self.caller = ContextCaller(
            context_id=record.context_id,
            run_id=None,
            operation_id=source.operation_id,
        )

    def record_result(self) -> None:
        """Keep the ended call of earlier code, which later code still reads."""

        state = self.snapshots.state
        ended = NativeOperationRecord(
            host_handle_source_operation_id=None,
            operation_id=OperationId("owned-result"),
            context_id=state.record.context_id,
            run_id=None,
            origin=CodeRunOperationOrigin(claim_message_id=MessageId("earlier-claim")),
            request=SyscallRequest(
                name="shell.spawn",
                result_authority=MessageAuthority.RUNTIME,
                arguments={},
            ),
            request_message_id=MessageId("owned-result-request"),
            requested_at=OccurredAt(1),
            deadline_at=None,
            returned_handle=True,
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.FAILED
            if self.failed
            else OperationOutcome.SUCCEEDED,
            result=None if self.failed else SyscallResult(value={"answer": "retained"}),
            error=SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("creation_failed"),
                developer=DeveloperDiagnostic(summary="Creation failed"),
                agent_sentence="Creation failed",
                details={},
            )
            if self.failed
            else None,
            terminal_message_id=MessageId("owned-result-ended"),
            terminal_at=OccurredAt(2),
        )
        self.snapshots.state = state.model_copy(
            update={"operations": state.operations.append(ended)}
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


@pytest.mark.anyio
@pytest.mark.parametrize("failed", [False, True])
async def test_an_owned_operation_result_remains_readable_by_later_code(
    tmp_path, failed
):
    fixture = _Fixture(tmp_path, _result_request(), failed=failed)
    fixture.record_result()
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
    fixture.record_result()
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
    prepared = await fixture.host().prepare(operation, request, ctx=fixture.context)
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


def _entry(start: Callable[[PreparedHandleWork | None], Awaitable[None]]):
    """The runner's side of a call, whose start commit is `start`."""

    entry = MagicMock(spec=["start", "queue", "hand_over", "measured"])
    entry.start = start
    return entry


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

    async def revoked_after_preparation(arguments, ctx):
        # The one check and the claim share the next hold: this is the last gap.
        prepared = await prepare(arguments, ctx)
        async with fixture.coordinator.hold():
            fixture.rules((channel, PermissionLevel.NONE))
        return prepared

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op("effect.use_channel", provider, prepare=revoked_after_preparation),
        owner=(OwnerScopeKind.CONTEXT, fixture.context.context_id),
    )
    request = SyscallRequest(
        name="effect.use_channel",
        result_authority=MessageAuthority.RUNTIME,
        arguments={},
    )

    async def claim(work: PreparedHandleWork | None) -> None:
        assert work is None
        claims.append(fixture.coordinator.held_by_current_task())

    with pytest.raises((PermissionDeniedError, PermissionUnavailableError)) as raised:
        await dispatcher.dispatch(request, fixture.context, _entry(claim))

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

    async def claim(work: PreparedHandleWork | None) -> None:
        assert work is None
        claims.append(fixture.coordinator.held_by_current_task())
        entered.set()
        await release.wait()

    async def editor() -> None:
        await entered.wait()
        async with fixture.coordinator.hold():
            edited.set()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(editor)
        tasks.start_soon(dispatcher.dispatch, request, fixture.context, _entry(claim))
        await entered.wait()
        with anyio.move_on_after(0.05):
            await edited.wait()
        assert not edited.is_set()
        release.set()
        await edited.wait()

    assert claims == [True]
    assert calls == [True]


@pytest.mark.anyio
@pytest.mark.parametrize("revoked", [False, True])
async def test_queued_work_leaves_only_under_the_permission_in_force_then(
    tmp_path, revoked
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
    sent: list[bool] = []
    starts: list[bool] = []
    queued: list[PreparedHandleWork] = []

    async def queue(ctx, depart: EffectDeparture) -> HandleWork:
        del ctx

        async def run() -> JsonValue:
            if revoked:
                async with fixture.coordinator.hold():
                    fixture.rules((channel, PermissionLevel.NONE))
            await depart()
            sent.append(True)
            return {"sent": True}

        return HandleWork(handle={}, run=run)

    async def prepare(arguments, ctx):
        del arguments, ctx
        return PreparedHandleWork(
            provider_input=MagicMock(), requirements=(requirement,), queue=queue
        )

    async def unused(arguments, ctx):
        raise AssertionError("Queued work is carried out by its queue")

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op("effect.use_channel", unused, prepare=prepare),
        owner=(OwnerScopeKind.CONTEXT, fixture.context.context_id),
    )

    async def start(work: PreparedHandleWork | None) -> None:
        assert work is None
        starts.append(fixture.coordinator.held_by_current_task())

    async def admitted(work: PreparedHandleWork) -> None:
        assert fixture.coordinator.held_by_current_task()
        queued.append(work)

    entry = _entry(start)
    entry.queue = admitted
    request = SyscallRequest(
        name="effect.use_channel",
        result_authority=MessageAuthority.RUNTIME,
        arguments={},
    )
    if revoked:
        with pytest.raises((PermissionDeniedError, PermissionUnavailableError)):
            await dispatcher.dispatch(request, fixture.context, entry)
    else:
        await dispatcher.dispatch(request, fixture.context, entry)
    assert len(queued) == 1
    assert starts == ([] if revoked else [True])
    assert sent == ([] if revoked else [True])
