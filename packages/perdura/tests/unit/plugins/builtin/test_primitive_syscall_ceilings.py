"""Local primitive budgets remain distinct from bounded secret settlement."""

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from threading import Event
from unittest.mock import Mock

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.direct_tool_invoker import direct_tool_invoker
from helpers.native_active_run import native_active_run, start_native_run
from helpers.native_external_runs import native_external_runs
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.run_owned_operations import UnexpectedRunOwnedOperations
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.unused_execution import (
    reject_unused_execution_profile,
)
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeUnknown,
    RecordedSyscallOutcomeUnknown,
    RecordedSyscallSuccess,
    SandboxSyscallRequest,
    SyscallName,
    operation_failure,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionUnavailableError,
)
from perdura.app.context_agent_secrets import ContextAgentSecrets
from perdura.app.context_host_operations import ContextHostOperations
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.app.secret_operations import (
    SecretOperationState,
)
from perdura.infra.persistence.context.layout import (
    context_filesystem_roots,
    context_runtime_root,
    context_store_root,
)
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.execution.live_step_context import (
    LiveStepKernelContextFactory,
)
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
    RecordedSandboxSyscallDispatcher,
    step_operation_origin,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import NativeFilesystemViews
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import build_context_filesystem_projection
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.context.execution_provider import ContextExecutionProvider
from perdura.plugins.builtin.context.workspace_management import (
    WorkspaceSecretsTool,
    WorkspaceStoreSecretTool,
)
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
)


def _primitive_registrations():
    return {
        registration.name: registration
        for registration in PrimitiveExecutionProvider().ops()
    }


def _context_registrations():
    return {
        registration.name: registration
        for registration in ContextExecutionProvider().ops()
    }


def test_secret_store_is_registered_settle() -> None:
    assert (
        _context_registrations()[ContextHostOperation.STORE_SECRET.value].ceiling
        is SyscallCeiling.SETTLE
    )


@pytest.mark.parametrize(
    "operation",
    (
        ContextHostOperation.LIST,
        ContextHostOperation.LIST,
        ContextHostOperation.SEARCH,
        ContextHostOperation.REFERENCE,
        ContextHostOperation.SETTINGS_SCHEMA,
        ContextHostOperation.SETTINGS,
        ContextHostOperation.CONFIGURE,
        ContextHostOperation.SECRETS,
        ContextHostOperation.CANCEL,
        ContextHostOperation.HISTORY,
    ),
)
def test_local_state_primitive_ops_are_bounded_by_the_step(
    operation: ContextHostOperation,
) -> None:
    registrations = _primitive_registrations()
    assert {registration.ceiling for registration in registrations.values()} == {
        SyscallCeiling.LOCAL
    }
    assert registrations["run.suspend"].ceiling is SyscallCeiling.LOCAL
    local_operation = _context_registrations()[operation.value]
    assert local_operation.name == operation.value
    assert local_operation.ceiling is SyscallCeiling.LOCAL


async def _secret_syscall_boundary(
    opened, root, context_id, run_id, step_id, monkeypatch
):
    access = LocalContextExecutionAccess(
        contexts=opened.contexts,
        commands=opened.commands,
        configurations=opened.configurations,
        coordinator=opened.coordinator,
        deadline=actor_test_deadline,
        instance_root=root,
    )
    secrets = ContextAgentSecrets(
        access=access,
        configurations=opened.configurations,
        coordinator=opened.coordinator,
        settings=opened.settings,
        clock=lambda: OccurredAt(time.time()),
    )
    host = ContextHostOperations(
        workspaces=Mock(),
        instance=Mock(),
        deliveries=Mock(),
        access=access,
        coordinator=opened.coordinator,
        secrets=secrets,
        runs=Mock(),
        reads=Mock(),
        settings=Mock(),
        plugins=Mock(),
        capabilities=Mock(),
        references=Mock(),
        run_control=Mock(),
        lifecycle=Mock(),
        messages=Mock(),
    )
    observed: list[float] = []
    replies = []
    operation_ids = []

    class ObservedEffect:
        def __init__(self, effect: PreparedEffectPort):
            self.effect = effect

        @property
        def provider_input(self):
            return self.effect.provider_input

        @property
        def requirements(self):
            return self.effect.requirements

        @property
        def target_evidence(self):
            return self.effect.target_evidence

        @property
        def ownership(self):
            return self.effect.ownership

        @property
        def disclosure(self):
            return self.effect.disclosure

        @property
        def refusal_aliases(self):
            return self.effect.refusal_aliases

        @property
        def display(self):
            return self.effect.display

        async def invoke(self, ctx):
            observed.append(anyio.current_effective_deadline() - anyio.current_time())
            return await self.effect.invoke(ctx)

        def close(self):
            self.effect.close()

    class ObservingPort:
        async def prepare(self, operation, request, *, caller, ctx):
            before_refusal = await opened.contexts.snapshot(context_id)
            with pytest.raises(PermissionError):
                await host.prepare(
                    operation,
                    request,
                    caller=caller.model_copy(update={"run_id": RunId("foreign")}),
                    ctx=ctx,
                )
            assert await opened.contexts.snapshot(context_id) == before_refusal
            effect = await host.prepare(operation, request, caller=caller, ctx=ctx)
            return ObservedEffect(effect)

    async def unused(*args, **kwargs):
        raise AssertionError("unused capability invoked")

    class NoMemory:
        owners = ()

        def __call__(self, owner):
            raise AssertionError("memory lookup")

        async def authorize(self, owner, access):
            raise AssertionError("memory authorization")

    snapshot = await opened.contexts.snapshot(context_id)
    run = snapshot.run(run_id)
    profile = SandboxProfile(profile_id="native-secret-budget")
    filesystem = build_context_filesystem_projection(
        user_namespace=FilesystemNamespace.TASK,
        user_owner_context_id=context_id,
        context_id=context_id,
        run_id=run_id,
        roots=context_filesystem_roots(root, context_id),
        user_root=(context_filesystem_roots(root, context_id)).workspace,
    )

    @asynccontextmanager
    async def current_file_policy() -> AsyncIterator[CurrentFilePolicy]:
        async with opened.configurations.current_lineage(context_id) as lineage:
            leaf = lineage.nodes[-1]
            yield CurrentFilePolicy(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=leaf.context_id,
                goal_epoch=leaf.permission_goal_epoch,
                lineage=lineage,
            )

    live = ContextLivePermissions(context_id, opened.configurations)

    class CurrentOperations(UnexpectedRunOwnedOperations):
        async def require_permissions(
            self,
            requirements,
            *,
            reason,
            ownership=(),
            disclosure=None,
            refusal_aliases=(),
            display=None,
        ):
            decision = await live.resolve(
                requirements, ownership=ownership, refusal_aliases=refusal_aliases
            )
            if decision.denied:
                raise PermissionDeniedError(decision.denied)
            if decision.missing:
                raise PermissionUnavailableError(decision.missing)

    factory = LiveStepKernelContextFactory(
        runtime_root=context_runtime_root(root, context_id),
        execution_profile_resolver=reject_unused_execution_profile,
        file_policy_resolver=current_file_policy,
        filesystem_views=NativeFilesystemViews(),
        context_id=context_id,
        workspace_context_id=run.configuration.workspace_id,
        context_lineage=tuple(item.context_id for item in run.configuration.lineage),
        run_id=run_id,
        workdir=None,
        private_root=filesystem.shared_root,
        filesystem_projection=filesystem,
        environment_root=root / "environment",
        media_inputs_root=root / "media-inputs",
        shared_dir=None,
        effective_sandbox_profile=profile,
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        settings=run.configuration.settings,
        input_resource_ids=(),
        readonly_resource_roots=(),
        pending_signals=frozenset(),
        runtime_config_resolver=unused,
        memory_runtime_resolver=NoMemory(),
        run_owned_operation_builder=lambda **kwargs: CurrentOperations(),
        context_operations=ObservingPort(),
        live_permissions=ContextLivePermissions(context_id, opened.configurations),
        gateway_sessions=Mock(),
        email_connections=Mock(),
        email_operations=Mock(),
        im_operations=Mock(),
    )
    dispatcher = VFSDispatcher()
    # The actual admitted registry above owns the public declarations. This
    # dispatcher isolates only the syscall ceiling and cancellation boundary.
    dispatcher.register_kernel_ops(
        tuple(ContextExecutionProvider().ops()),
        owner=(OwnerScopeKind.CONTEXT, str(context_id)),
    )
    boundary = RecordedSandboxSyscallDispatcher(
        goal_grants=GoalApprovalGrants(),
        context_id=context_id,
        run_id=run_id,
        access=opened.contexts,
        executor=BoundVfsSyscallExecutor(dispatcher, factory),
        argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
        visible_tool_owner=lambda name: None,
        secret_parameters=opened.configurations.runtime_for(
            run.configuration
        ).registry.resolve_syscall_secret_parameters,
        result_authority=lambda _tool_name: MessageAuthority.RUNTIME,
        hook_registry=RuntimeHookRegistry(),
        clock=lambda: OccurredAt(time.time()),
        origin_resolver=step_operation_origin,
        value_repository=FilesystemPythonValueRepository(
            context_store_root(root, context_id)
        ),
    )

    class Wire:
        @property
        def context_id(self):
            return context_id

        async def sys_call(self, name, arguments):
            op_id = OperationId(f"secret-budget-{len(operation_ids)}")
            operation_ids.append(op_id)
            reply = await boundary(
                SandboxSyscallRequest(
                    operation_id=op_id,
                    step_id=step_id,
                    deadline_at=OccurredAt(time.time() + 60),
                    name=SyscallName(name),
                    arguments=arguments,
                )
            )
            replies.append(reply)
            if isinstance(reply.outcome, RecordedSyscallSuccess):
                return reply.outcome.result.value
            raise operation_failure(reply.outcome.kind, reply.outcome.error)

    monkeypatch.setattr("perdura.abi.tool.handle.get_tool_invoker", direct_tool_invoker)
    return snapshot, observed, operation_ids, replies, Wire()


@pytest.mark.anyio
async def test_secret_listing_guard_uses_the_step_budget_at_the_actual_syscall_boundary(
    tmp_path, monkeypatch
):
    """The installed workspace declaration reaches the actual syscall guard."""
    root = tmp_path
    async with native_active_run(root, builtin_plugins=("tool-context",)) as (
        opened,
        context_id,
        run_id,
        step_id,
    ):
        (
            snapshot,
            observed,
            operation_ids,
            replies,
            wire,
        ) = await _secret_syscall_boundary(
            opened, root, context_id, run_id, step_id, monkeypatch
        )
        value = await _management_tool(WorkspaceSecretsTool, wire)()
        assert value == []
        after = await opened.contexts.snapshot(context_id)
        assert after.record == snapshot.record
        operation = after.operations.get(operation_ids[0])
        assert operation is not None
        assert (operation.context_id, operation.run_id) == (context_id, run_id)
        assert operation.outcome is not None
        assert isinstance(replies[0].outcome, RecordedSyscallSuccess)
        # Listing reads local state: no class wall clock, only what the Step
        # has available after its reserve.
        inline_seconds = SyscallCeiling.INLINE.seconds
        assert inline_seconds is not None
        assert observed and observed[0] > inline_seconds, observed


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ("set_batch", "mark_committed"))
async def test_context_secret_backend_wait_is_cancelled_at_settle(
    tmp_path, monkeypatch, phase
):
    """Actual guard component; the full sandbox settlement case remains separate."""
    settle_seconds = SyscallCeiling.SETTLE.seconds
    assert settle_seconds is not None
    async with native_external_runs(
        tmp_path, builtin_plugins=("tool-context",)
    ) as opened:
        response = await opened.client.post(
            "/api/v1/contexts",
            headers={"Idempotency-Key": f"secret-cancel-{phase}"},
            json={
                "goal": "Exercise cancellable Context secret storage",
                "spec": {
                    "model_id": "model",
                    "mcp_servers": [],
                    "sandbox": "workspace-write",
                    "plugins": [
                        str(source) for source in opened.builtin_plugin_sources
                    ],
                },
            },
        )
        assert response.status_code == 200, response.text
        context_id = ContextId(response.json()["context_id"])
        await opened.conversation.dispatch_pending_context_conversation(context_id)
        state = await opened.contexts.snapshot(context_id)
        (run,) = state.runs
        run_id = run.invocation.run_id
        step_id = await start_native_run(opened, context_id, run_id)
        before, observed, operation_ids, replies, wire = await _secret_syscall_boundary(
            opened, tmp_path, context_id, run_id, step_id, monkeypatch
        )
        backend_entered = anyio.Event()
        call_finished = anyio.Event()
        release_backend = Event()
        worker_finished = Event()
        original = getattr(opened.secret_backend, phase)

        backend_commands: list[CommandId] = []

        def blocked_backend(command_id: CommandId, *arguments):
            backend_commands.append(command_id)
            anyio.from_thread.run_sync(backend_entered.set)
            try:
                if not release_backend.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    raise TimeoutError("Test did not release the secret backend")
                return original(command_id, *arguments)
            finally:
                worker_finished.set()

        monkeypatch.setattr(opened.secret_backend, phase, blocked_backend)
        delivered_before_release = False
        caught = None

        async def release_stalled_worker():
            await backend_entered.wait()
            # A failed cancellation must also end the test and release its thread.
            with anyio.move_on_after(settle_seconds + 1):
                await call_finished.wait()
            release_backend.set()

        try:
            async with anyio.create_task_group() as group:
                group.start_soon(release_stalled_worker)
                try:
                    await _management_tool(WorkspaceStoreSecretTool, wire)(
                        "controlled-store", "test-credential"
                    )
                except OperationOutcomeUnknown as error:
                    caught = error
                    delivered_before_release = not release_backend.is_set()
                finally:
                    call_finished.set()
                    release_backend.set()
                listed = await _management_tool(WorkspaceSecretsTool, wire)()
                group.cancel_scope.cancel()
        finally:
            release_backend.set()
            with anyio.CancelScope(shield=True):
                finished = await anyio.to_thread.run_sync(
                    worker_finished.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
            assert finished, "Secret backend thread must exit before fixture teardown"

        assert delivered_before_release, "The guard must stop waiting on the backend"
        assert caught is not None
        assert str(caught.error.code) == "syscall_ceiling_expired"
        assert caught.error.category.value == "timeout"
        assert isinstance(replies[0].outcome, RecordedSyscallOutcomeUnknown)
        assert isinstance(replies[1].outcome, RecordedSyscallSuccess)
        assert observed[0] <= settle_seconds
        after = await opened.contexts.snapshot(context_id)
        operation = after.operations.get(operation_ids[0])
        assert operation is not None
        assert operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
        assert after.active_step(run_id) == before.active_step(run_id)
        assert after.run(run_id).phase == before.run(run_id).phase
        command_id = backend_commands[0]
        receipt = await opened.contexts.read_command_receipt(context_id, command_id)
        backend_operation = opened.secret_backend.receipt(command_id)
        assert backend_operation is not None
        if phase == "set_batch":
            assert listed == []
            assert after.record == before.record
            assert receipt is None
            assert backend_operation.state is SecretOperationState.PREPARED
        else:
            assert isinstance(listed, list)
            assert [item["name"] for item in listed] == ["controlled-store"]
            assert receipt is not None
            assert backend_operation.state is SecretOperationState.FINALIZED
            assert (
                after.record.declarations.secret_bindings[0].revision
                == backend_operation.revision
            )


def _management_tool(tool_type, wire):
    tool = tool_type()
    tool.setup(wire)
    return tool
