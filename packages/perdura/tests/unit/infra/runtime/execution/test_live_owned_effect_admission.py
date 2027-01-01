"""Prepared ownership is scoped to actual actors, Operations and current NONE."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.code_call_operations import (
    CodeCallContext,
    communication_services,
    installed_runtime,
    open_code_call_context,
)
from helpers.live_step_contexts import live_step_contexts
from helpers.lived_context import open_lived_context
from helpers.native_filesystem_views import HeldViewLookup
from helpers.recorded_call_operations import with_call
from helpers.task_environment import host_file_service_context
from helpers.unused_execution import reject_unused_execution_profile
from helpers.verified_routes import bind_filesystem_admission
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextOperationPort,
    ContextTargetRequest,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.handle_work import (
    EffectDeparture,
    HandleWork,
    PreparedHandleWork,
)
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.syscall import (
    OperationPhase,
    SyscallRequest,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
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
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
)
from perdura.app.context_actor_access import (
    ContextAccessDenied,
)
from perdura.app.context_host_operations import ContextHostOperations
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.persistence.context.layout import (
    context_runtime_root,
)
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_live_permissions import HeldPermissionLineage
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimeResolver
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.rows import context_record
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    OperationId,
    RunId,
    StepId,
)


class _QuietAdvance:
    async def receive(self) -> LogPosition:
        return LogPosition(0)

    async def aclose(self) -> None:
        return None


class _Fixture:
    """Code of one Context making a call nobody can be asked about."""

    def __init__(self, root: Path, code: CodeCallContext) -> None:
        self.root = root
        self.code = code
        self.coordinator = code.coordinator
        self.host_security = HostSecurity()
        self.queries = installed_runtime(code, security=lambda: self.host_security)
        self.permissions = ContextLivePermissions(
            code.context_id,
            HeldPermissionLineage(code, self.queries, self.coordinator),
        )
        self.access = LocalContextExecutionAccess(
            contexts=code,
            commands=code,
            configurations=self.queries,
            coordinator=self.coordinator,
            deadline=LocalDeadline.idle_only,
            instance_root=root,
        )

    async def begin(self, request: SyscallRequest) -> None:
        """Record the call of the running code, and what it is handed."""

        code, root = self.code, self.root
        record = await code.records_call(
            str(request.name), request.arguments, phase=OperationPhase.EXECUTING
        )
        projection = build_context_filesystem_projection(
            user_namespace=FilesystemNamespace.HOST,
            context_id=code.context_id,
            run_id=None,
            roots=ContextFilesystemRoots(
                workspace_namespace=FilesystemNamespace.HOST,
                workspace=root,
                shared=root / "shared",
            ),
            user_root=root,
        )
        self.executor = with_call(
            code.executor(
                record,
                services=communication_services(code)
                | {
                    "configurations": self.queries,
                    "live_permissions": self.permissions,
                    "filesystem_projection": projection,
                },
            ),
            access=self.access,
        )
        self.factory = live_step_contexts(
            context_id=code.context_id,
            workspace_context_id=None,
            context_lineage=(code.context_id,),
            run_id=None,
            workdir=root,
            private_root=root / "private",
            filesystem_projection=projection,
            filesystem_views=HeldViewLookup(),
            file_policy_resolver=self.policy,
            execution_profile_resolver=reject_unused_execution_profile,
            runtime_root=context_runtime_root(root, code.context_id),
            environment_root=root / "environment",
            media_inputs_root=root / "media",
            shared_dir=None,
            sandbox_profile_resolver=lambda: SandboxProfile(profile_id="test"),
            readonly_resource_roots=(),
            process_boundary_resolver=lambda: ResolvedProcessBoundary(
                kind=ProcessBoundaryKind.MANAGED_PROCESS,
                guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
            ),
            settings=(await code.rows(context_record)).declarations.settings,
            pending_signals=frozenset(),
            runtime_config_resolver=MagicMock(),
            memory_runtime_resolver=MagicMock(spec=MemoryRuntimeResolver),
            run_owned_operation_builder=lambda **values: with_call(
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
            request=record.request,
            operation_id=record.operation_id,
            operation_origin=record.origin,
            step_id=None,
            deadline=LocalDeadline.idle_only(),
        )
        self.caller = ContextCaller(
            context_id=code.context_id,
            run_id=None,
            operation_id=record.operation_id,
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

    async def rules(self, *pairs):
        """The operator states these rules, and no other."""

        await self.code.held.permits(
            *(
                ObjectPermissionRule(
                    id=f"operator-{index}",
                    object=target,
                    level=level,
                    lifetime=PermissionRuleLifetime.CONTINUING,
                    owner_context_id=self.code.context_id,
                    provenance=PermissionRuleProvenance.OPERATOR_EDIT,
                )
                for index, (target, level) in enumerate(pairs)
            )
        )

    def host(self):
        return ContextHostOperations(
            workspaces=MagicMock(),
            instance=MagicMock(),
            deliveries=MagicMock(),
            access=self.access,
            coordinator=self.coordinator,
            reads=MagicMock(),
            settings=MagicMock(),
            secrets=MagicMock(),
            plugins=MagicMock(),
            capabilities=MagicMock(),
            run_control=MagicMock(),
            lifecycle=MagicMock(),
            messages=MagicMock(),
        )


_FOREIGN = ContextId("foreign")


def _result_request(result: str = "owned-result", **extra):
    return SyscallRequest(
        name=OperationOperation.RESULT_READ.value,
        result_authority=MessageAuthority.RUNTIME,
        arguments={"operation_id": result, "settle_seconds": 0.0, **extra},
    )


@asynccontextmanager
async def _opened(
    root: Path,
    request: Callable[[str], SyscallRequest] = _result_request,
    *,
    failed: bool = False,
) -> AsyncIterator[_Fixture]:
    """Earlier code left one result; later code, unattended, makes `request`.

    An unrelated Context stands beside it.
    """

    code = await open_code_call_context(root)
    unrelated = await open_lived_context(root / "foreign.db", context_id=_FOREIGN)
    held, read, now = code.held, code.read, code.now

    async def read_either(context_id, question):
        if context_id == _FOREIGN:
            return await unrelated.store.read(question)
        return await read(context_id, question)

    async def now_either(context_id):
        if context_id == _FOREIGN:
            return await unrelated.now(context_id)
        return await now(context_id)

    code.read, code.now = read_either, now_either
    # A waiting call looks again at once instead of waiting for another writer.
    code.subscribe = lambda _context_id: _QuietAdvance()
    try:
        ended = await held.calls(code.claim, "shell.spawn", {})
        ended = (
            await held.breaks(ended)
            if failed
            else await held.returns(ended, {"answer": "retained"})
        )
        await held.store.step(
            lambda tx: tx.put(ended.model_copy(update={"returned_handle": True}))
        )
        await held.ends(code.claim)
        await held.concludes(code.inference, turn=1)
        # Nobody can be asked for what unattended work runs.
        await held.store.step(
            lambda tx: tx.put(
                ExecutionSettings(interaction_mode=RunInteractionMode.NON_INTERACTIVE)
            )
        )
        code.claim = await held.runs(
            "later", await held.answers(await held.hears("Go on"))
        )
        fixture = _Fixture(root, code)
        fixture.result_id = str(ended.operation_id)
        await fixture.begin(request(fixture.result_id))
        yield fixture
    finally:
        await unrelated.close()
        await held.close()


@pytest.mark.anyio
@pytest.mark.parametrize("failed", [False, True])
async def test_an_owned_operation_result_remains_readable_by_later_code(
    tmp_path, failed
):
    async with _opened(tmp_path, failed=failed) as fixture:
        await _reads_the_result(fixture, failed)


async def _reads_the_result(fixture: _Fixture, failed: bool) -> None:
    prepared = await fixture.executor.prepare_host_operation(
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
    async with _opened(tmp_path) as fixture:
        foreign = replace(fixture.context, **{field: value})
        with pytest.raises((ContextAccessDenied, ValueError)):
            await fixture.executor.prepare_host_operation(
                OperationOperation.RESULT_READ,
                fixture.context.request.arguments,
                foreign,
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
    async with _opened(
        tmp_path, lambda result: _result_request(result, **extra)
    ) as fixture:
        with pytest.raises(ContextAccessDenied):
            await fixture.executor.prepare_host_operation(
                OperationOperation.RESULT_READ,
                fixture.context.request.arguments,
                fixture.context,
            )


@pytest.mark.anyio
@pytest.mark.parametrize("target", ["context", "operation"])
async def test_current_none_precedes_operation_read_ownership(tmp_path, target):
    async with _opened(tmp_path) as fixture:
        prepared = await fixture.executor.prepare_host_operation(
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
            await fixture.rules(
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
        ContextHostOperation.SECRETS,
    ],
)
async def test_context_preparation_uses_its_actual_owned_object_and_current_none(
    tmp_path, operation
):
    context_id = ContextId("context-1")
    request = ContextTargetRequest(context_id=context_id)
    raw = request.model_dump(mode="json", exclude_unset=True)
    async with _opened(
        tmp_path,
        lambda _result: SyscallRequest(
            name=operation.value,
            result_authority=MessageAuthority.RUNTIME,
            arguments=raw,
        ),
    ) as fixture:
        prepared = await fixture.host().prepare(operation, request, ctx=fixture.context)
        try:
            target = ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=fixture.context.context_id
            )
            assert prepared.requirements[0].object == target
            assert prepared.requirements[0].level is (
                PermissionLevel.READ
                if operation is ContextHostOperation.SECRETS
                else PermissionLevel.READ_WRITE
            )
            await fixture.context.require_permissions(
                prepared.requirements, ownership=prepared.ownership
            )
            await fixture.rules((target, PermissionLevel.NONE))
            await fixture.context.require_permissions(
                prepared.requirements, ownership=prepared.ownership
            )
        finally:
            prepared.close()


@pytest.mark.anyio
async def test_a_context_operation_does_not_cross_an_unrelated_actor(tmp_path):
    request = ContextTargetRequest(context_id=ContextId("foreign"))
    async with _opened(
        tmp_path,
        lambda _result: SyscallRequest(
            name=ContextHostOperation.SECRETS.value,
            result_authority=MessageAuthority.RUNTIME,
            arguments=request.model_dump(mode="json", exclude_unset=True),
        ),
    ) as fixture:
        await fixture.rules(
            (
                AllPermissionObjects(instance_id=LOCAL_INSTANCE_ID),
                PermissionLevel.READ_WRITE,
            )
        )
        with pytest.raises(ContextAccessDenied):
            await fixture.host().prepare(
                ContextHostOperation.SECRETS,
                request,
                ctx=fixture.context,
            )


@pytest.mark.anyio
async def test_owned_defaults_do_not_become_a_grant_on_another_request(tmp_path):
    async with _opened(tmp_path) as fixture:
        target = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=fixture.context.context_id
            ),
            level=PermissionLevel.READ,
        )
        await fixture.context.require_permissions((target,), ownership=(target,))
        second_source = await fixture.code.records_call(
            str(fixture.context.request.name),
            fixture.context.request.arguments,
            phase=OperationPhase.EXECUTING,
        )
        second = fixture.factory(
            request=second_source.request,
            operation_id=second_source.operation_id,
            operation_origin=second_source.origin,
            step_id=fixture.context.step_id,
            deadline=LocalDeadline.idle_only(),
        )
        await second.require_permissions((target,))
        await fixture.rules((target.object, PermissionLevel.NONE))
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
    async with _opened(tmp_path) as fixture:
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
                await fixture.rules(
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
        effect.display = None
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
    async with _opened(tmp_path) as fixture:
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
                await fixture.rules((channel, PermissionLevel.NONE))
            return prepared

        dispatcher = VFSDispatcher()
        dispatcher.register_kernel_op(
            kernel_op(
                "effect.use_channel",
                provider,
                prepare=revoked_after_preparation,
                ceiling=SyscallCeiling.INLINE,
            ),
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

        with pytest.raises(
            (PermissionDeniedError, PermissionUnavailableError)
        ) as raised:
            await dispatcher.dispatch(request, fixture.context, _entry(claim))

        assert raised.value.requirements == (requirement,)
        assert calls == []
        assert claims == []


@pytest.mark.anyio
async def test_effect_claim_holds_admission_until_the_execution_record_is_appended(
    tmp_path,
):
    async with _opened(tmp_path) as fixture:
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
            kernel_op(
                "effect.use_channel",
                provider,
                prepare=prepare,
                ceiling=SyscallCeiling.INLINE,
            ),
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
            tasks.start_soon(
                dispatcher.dispatch, request, fixture.context, _entry(claim)
            )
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
    async with _opened(tmp_path) as fixture:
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
                        await fixture.rules((channel, PermissionLevel.NONE))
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
            kernel_op(
                "effect.use_channel",
                unused,
                prepare=prepare,
                ceiling=SyscallCeiling.INLINE,
            ),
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
