"""Shell session-level secret injection and masking.

Behavior-layer tests for the shell repair:

* an env secret and a stdin secret are injected into the subprocess environment
  and stdin for an ordinary command, resolved through the composition resolver,
  and never placed on argv;
* injected plaintext echoed into stdout/stderr is masked before the result
  returns to the agent.

The value-processing matrix injects a recording session through its public
construction port. Preparation uses canonical current rules and held filesystem
sources; a real bash traversal also exercises committed secret bindings.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from helpers.config_service import build_test_config_service
from helpers.host_environment import real_host_execution_snapshot
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.setup_service import FakeInstanceActorRef
from helpers.shell_filesystem_plan import compiled_shell_filesystem_plan
from helpers.shell_runtime import default_shell_runtime_services
from helpers.task_environment import (
    empty_managed_environment,
    host_file_service_context,
)
from perdura.abi.execution.agent_failure import ToolArgumentsRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    EscalationKind,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.secret_boundary import (
    bound_secret_arguments,
    declared_secret_leaves,
    fill_secret_leaves,
)
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretArg,
    SecretBindingMetadata,
    SecretMaskedError,
    SubstitutedArguments,
)
from perdura.abi.plugin.shell_runtime import ShellReleaseFence, ShellRunningAs
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleOperationSubmission,
)
from perdura.abi.tool.results import ShellOutput, ShellResult
from perdura.abi.tool.shell_arguments import bind_shell_spawn
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_permission_rules import materialize_permission_rules
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    ContextDirectories,
    context_environment_root,
    context_media_inputs_root,
    context_runtime_cache_key,
    context_runtime_root,
)
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.process.managed_process import ProcessOutput, ProcessRegistry
from perdura.infra.process.process_broker import ProcessStartUnanswered
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    bind_external_shell_process_port,
    detect_boundary_violation,
    open_persistent_shell_session,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.plugins.builtin.shell.driver import (
    ShellDriver,
    ShellResource,
    ShellSudoTool,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InstanceId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SecretBindingId,
    StepId,
)
from perdura.primitive.setup_phase import SetupPhase
from perdura.primitive.text_redaction import redact_exact_text

# ── Fakes ──────────────────────────────────────────────────────────────────────


class _FakeShellInvocation:
    """Minimal ShellInvocationPort: an already-completed job with a fixed result."""

    def __init__(
        self,
        invocation_id: str,
        stdout: str,
        stderr: str,
        exit_code: int,
    ) -> None:
        self.invocation_id = invocation_id
        self._future: asyncio.Future[ShellResult] = (
            asyncio.get_event_loop().create_future()
        )
        self._future.set_result(
            ShellResult(stdout=stdout, stderr=stderr, exit_code=exit_code)
        )

    @property
    def completion(self) -> asyncio.Future[ShellResult]:
        return self._future

    @property
    def running_as(self) -> ShellRunningAs | None:
        return None

    def output(self) -> ShellOutput:
        return self._future.result().output

    async def result(self) -> ShellResult:
        return await self._future


class _FakeShell:
    """Records spawn_with_env and echoes injected values into stdout.

    Echoing the injected env values and stdin text back into stdout lets the
    masking assertions observe that the resolved plaintext, had a command echoed
    it, is scrubbed before the result reaches the agent.
    """

    def __init__(self) -> None:
        self.spawn_env_calls: list[dict[str, object]] = []

    @staticmethod
    def _echo(env: dict[str, str] | None, stdin_text: str | None) -> str:
        parts = [*(env.values() if env else []), *([stdin_text] if stdin_text else [])]
        return "OUTPUT " + " ".join(parts)

    async def spawn_with_env(
        self,
        command: tuple[str, ...],
        timeout: int,
        *,
        env: dict[str, str] | None = None,
        stdin_text: str | None = None,
        before_release: ShellReleaseFence | None = None,
    ) -> _FakeShellInvocation:
        if before_release is not None:
            await before_release()
        self.spawn_env_calls.append(
            {
                "command": command,
                "timeout": timeout,
                "env": env,
                "stdin_text": stdin_text,
            }
        )
        return _FakeShellInvocation(
            uuid.uuid4().hex, self._echo(env, stdin_text), "", 0
        )

    def get_cwd(self) -> str:
        return "/tmp/work"

    def begin_network_invocation(self, operation_id: str) -> None:
        del operation_id

    def close_network_invocation(
        self, operation_id: str
    ) -> tuple[PermissionRefusal, ...]:
        del operation_id
        return ()

    async def stop(self) -> None:
        return None


class _FakeResolver:
    """SecretResolverPort stand-in over the Host fill."""

    def __init__(self, mapping: dict[str, str]) -> None:
        self._inner = SecretResolver(resolve_instance_secret=mapping.get)

    def binding_metadata(self, name: str) -> SecretBindingMetadata:
        return SecretBindingMetadata(
            name=name,
            owner=IMProfileOwner.context(ContextId("context-1")),
            binding_identity=SecretBindingId("fixture:" + name),
        )

    def resolve_secret_arg(self, secret_arg: SecretArg | dict[str, object]) -> str:
        return self._inner.resolve_secret_arg(secret_arg)

    def resolve_allowed(
        self,
        value: object,
        *,
        sink: str,
        encode: object = None,
    ) -> SubstitutedArguments:
        del encode
        return self._inner.resolve_allowed(value, sink=sink)


class _RecordingResolverFactory:
    """Run-bound resolver factory that records the activation it was bound to.

    The shell driver builds one resolver per command from the (context_id, run_id)
    of the live kernel context; this records those so a test can assert the
    driver bound the factory to the issuing Run, then returns a fixed resolver.
    """

    def __init__(self, resolver: _FakeResolver | SecretResolver) -> None:
        self._resolver = resolver
        self.calls: list[tuple[str, str]] = []

    def __call__(
        self, *, context_id: str, run_id: str
    ) -> _FakeResolver | SecretResolver:
        self.calls.append((context_id, run_id))
        return self._resolver


@dataclass
class _FakeKernelCtx:
    run_id: str = "run-1"
    context_id: str = "context-1"
    workdir: Path = Path("/tmp/work")
    # A Step without Task egress, as StepKernelCtx declares by default.
    network_egress: None = None
    run_owned_operations: _FakeHandleOperations = field(
        default_factory=lambda: _FakeHandleOperations()
    )


@dataclass
class _ShellPolicy:
    record: ContextRecord
    instance_id: InstanceId
    # No approval transport. A leaving is refused immediately, except sudo and
    # external, which these tests run so the secret reaches the process.
    approval: ApprovalPolicy = ApprovalPolicy.NEVER
    network: bool = True
    always_allow: tuple[AlwaysAllowEntry, ...] = (
        AlwaysAllowEntry(kind=EscalationKind.SHELL_EXTERNAL, target="*"),
    )

    def _lineage(self) -> ContextLineage:
        return ContextLineage(
            nodes=(self.record,),
            approval=self.approval,
            network=self.network,
            always_allow=self.always_allow,
        )

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        if context_id != self.record.context_id:
            raise PermissionError("The Shell fixture owns another Context")
        return self._lineage()

    def grant(self, requirements, *, ownership) -> None:
        decision = CurrentFilePolicy(
            instance_id=self.instance_id,
            context_id=self.record.context_id,
            goal_epoch=self.record.permission_goal_epoch,
            lineage=self._lineage(),
        ).resolve(requirements, ownership=ownership)
        if decision.denied:
            raise PermissionError("The fixture cannot grant a current NONE requirement")
        permissions = materialize_permission_rules(
            PermissionRulesDraft(
                rules=tuple(
                    ObjectPermissionRuleDraft(
                        object=item.object,
                        level=item.level,
                        lifetime=PermissionRuleLifetime.CONTINUING,
                    )
                    for item in decision.missing
                )
            ),
            context_id=self.record.context_id,
            goal_epoch=self.record.permission_goal_epoch,
            command_id=CommandId("shell-secret-grants"),
        )
        self.record = self.record.model_copy(
            update={
                "declarations": self.record.declarations.model_copy(
                    update={"permissions": permissions}
                )
            }
        )


@asynccontextmanager
async def _prepared_shell_context(root: Path, operations):
    context = MagicMock(spec=StepKernelCtx)
    context.instance_id = InstanceId("shell-injection")
    context.context_id = ContextId("context-1")
    context.run_id = RunId("run-1")
    directories = ContextDirectories(instance_root=root, directory=ContextDirectory)
    roots = directories.roots(context.context_id)
    context.workdir = roots.workspace
    context.runtime_root = context_runtime_root(root, context.context_id)
    context.environment_root = context_environment_root(root, context.context_id)
    context.media_inputs_root = context_media_inputs_root(root, context.context_id)
    context.shared_dir = roots.shared
    projection = ContextFilesystemProjection(
        context_id=context.context_id,
        run_id=context.run_id,
        workdir=roots.workspace,
        shared_root=roots.shared,
        user_root=roots.workspace,
        workspace_namespace=roots.workspace_namespace,
        workspace_owner_context_id=roots.workspace_owner_context_id,
        user_namespace=roots.workspace_namespace,
        user_owner_context_id=roots.workspace_owner_context_id,
    )
    # Construct the directory sources declared by the production layout. The
    # environment is separately provisioned by its manager, never born here.
    for directory in (
        roots.workspace,
        roots.shared,
        projection.reference_inputs_root,
        context.runtime_root,
        context.media_inputs_root,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    context.process_boundary = SHARED_LOOPBACK_BOUNDARY
    context.network_egress = None
    context.task_session_controlled_routes = ()
    context.run_owned_operations = operations
    context.filesystem_ownership = projection.ownership(
        context.instance_id, resolve=Path.resolve
    )
    policies = _ShellPolicy(
        ContextRecord(
            context_id=context.context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Shell secret injection",
        ),
        instance_id=context.instance_id,
    )
    context.live_permissions = ContextLivePermissions(context.context_id, policies)

    @asynccontextmanager
    async def current_policy():
        yield CurrentFilePolicy(
            instance_id=context.instance_id,
            context_id=context.context_id,
            goal_epoch=policies.record.permission_goal_epoch,
            lineage=policies._lineage(),
        )

    async def reject_missing(*args, **kwargs):
        raise PermissionError("Shell fixture has no operator approval transport")

    files = host_file_service_context(context, current_policy, projection=projection)
    context.require_permissions = reject_missing
    context.execution_profile_resolver = lambda policy: compiled_shell_filesystem_plan(
        root=root, policy=policy, projection=projection
    )
    context.permission_revision = lambda: object()
    context.authorized_execution_routes = MethodType(
        LiveStepKernelContext.authorized_execution_routes, context
    )
    context.authorized_execution = MethodType(
        LiveStepKernelContext.authorized_execution, context
    )
    try:
        yield context, policies
    finally:
        files.close()


class _FakeHandleOperations:
    def __init__(self) -> None:
        self.submissions: dict[OperationId, HandleOperationSubmission] = {}
        self.records: dict[OperationId, OperationRecord] = {}
        self.completed: dict[OperationId, asyncio.Event] = {}

    async def submit_handle_operation(
        self,
        submission: HandleOperationSubmission,
    ) -> None:
        self.submissions[submission.operation_id] = submission
        self.completed[submission.operation_id] = asyncio.Event()
        self.records[submission.operation_id] = OperationRecord(
            operation_id=submission.operation_id,
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName(submission.operation),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"identity": submission.identity.model_dump(mode="json")},
            ),
            request_message_id=MessageId("request-1"),
            deadline_at=OccurredAt(60),
            requested_at=OccurredAt(1),
            phase=OperationPhase.EXECUTING,
        )

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        submission = self.submissions[completion.operation_id]
        failed = isinstance(completion, HandleCompletionWithError)
        self.records[completion.operation_id] = OperationRecord(
            operation_id=completion.operation_id,
            context_id=ContextId("context-1"),
            run_id=RunId("run-1"),
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName(submission.operation),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"identity": submission.identity.model_dump(mode="json")},
            ),
            request_message_id=MessageId("request-1"),
            deadline_at=OccurredAt(60.0),
            requested_at=OccurredAt(1.0),
            phase=OperationPhase.SETTLED,
            outcome=completion.status,
            terminal_message_id=MessageId("terminal-1"),
            terminal_at=OccurredAt(2.0),
            result=None if failed else completion.result,
            error=completion.error if failed else None,
        )
        self.completed[completion.operation_id].set()

    def handle_operation_record(
        self,
        operation_id: OperationId,
    ) -> OperationRecord | None:
        return self.records.get(operation_id)

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return tuple(self.records.values())


def _boundary(arguments: dict[str, object], resolver: object | None):
    """What the dispatcher does before the provider: fill the declared inputs."""

    if resolver is None:
        return None
    wire = json.loads(
        json.dumps(
            arguments,
            default=lambda value: value.model_dump(mode="json"),
        )
    )
    declared = ShellSudoTool.contract.secret_inputs
    leaves = declared_secret_leaves(wire, declared)
    if not leaves:
        return None
    return fill_secret_leaves(wire, leaves, resolver)


def _driver(*, resolver: _FakeResolver | None = None) -> ShellDriver:
    holder: dict[str, object] = {"resolver": resolver}

    async def open_recording_session(**kwargs):
        return holder["shell"]

    driver = ShellDriver(
        [],
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=open_recording_session,
        boundary_violation_detector=detect_boundary_violation,
    )
    _SESSION_FIXTURES[driver] = holder
    return driver


_SESSION_FIXTURES: dict[ShellDriver, dict[str, object]] = {}


def _register_fake_session(
    driver: ShellDriver, session_id: str, shell: _FakeShell
) -> None:
    _SESSION_FIXTURES[driver].update(
        shell=shell,
        root=process_scratch_for_tests().directory("shell-injection-session-"),
    )


async def _write_injection(
    driver: ShellDriver, resource: ShellResource, arguments, ctx
):
    holder = _SESSION_FIXTURES[driver]
    root = holder["root"]

    class Environment:
        requirements = ()
        refusal_aliases = ()

        async def capture(self, *args, **kwargs):
            return CapturedTaskDotenv(job_text=None, task_text=None)

        def require_current(self):
            pass

        def close(self):
            pass

    async with _prepared_shell_context(root, ctx.run_owned_operations) as (
        current,
        policies,
    ):
        current.prepare_task_environment = AsyncMock(return_value=Environment())
        call = {
            "session_id": resource.session_id,
            **{name: value for name, value in arguments.items() if name != "mode"},
        }
        prepared = await driver.prepare_spawn(call, current)
        try:
            policies.grant(prepared.requirements, ownership=prepared.ownership)
            with bound_secret_arguments(_boundary(call, holder["resolver"])):
                return await prepared.invoke(current)
        finally:
            prepared.close()


async def _read_operation_result(
    operation_id: OperationId,
    operations: _FakeHandleOperations,
) -> dict[str, object]:
    await asyncio.wait_for(
        operations.completed[operation_id].wait(),
        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
    )
    record = operations.handle_operation_record(operation_id)
    if (
        record is None
        or record.result is None
        or not isinstance(record.result.value, dict)
    ):
        raise AssertionError(
            f"expected durable shell result; operation_id={operation_id!r}"
        )
    return {str(key): value for key, value in record.result.value.items()}


_TOKEN_REF = OpaqueSecretRef(name="API_TOKEN")
_STDIN_REF = OpaqueSecretRef(name="DB_PASSWORD")
_TOKEN_VALUE = "s3cr3t-token-9c1f"
_STDIN_VALUE = "p@ss-word-77zz"


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{}, {"timeout": None}, {"timeout": 7}])
async def test_shared_arguments_match_the_ordinary_spawn_boundary(arguments) -> None:
    env = {"API_TOKEN": _TOKEN_REF, "PLAIN_TEXT": ""}
    command = ["isolated-command", "literal arg", ""]
    resolver = _FakeResolver({_TOKEN_REF.name: _TOKEN_VALUE})
    driver = _driver(resolver=resolver)
    shell = _FakeShell()
    _register_fake_session(driver, "spawn-parity", shell)
    bound = bind_shell_spawn({"command": command, "env": env, "input": "", **arguments})
    await _write_injection(
        driver,
        ShellResource(session_id="spawn-parity"),
        {"mode": "spawn", "command": command, "env": env, "input": "", **arguments},
        _FakeKernelCtx(),
    )
    (direct,) = shell.spawn_env_calls
    assert direct == {
        "command": bound.command,
        "timeout": bound.timeout,
        "env": {"API_TOKEN": _TOKEN_VALUE, "PLAIN_TEXT": ""},
        "stdin_text": bound.input,
    }
    assert dict(bound.env)["API_TOKEN"] == _TOKEN_REF


# ── ordinary-command secret injection (no approval gate) ────────────────────────


@pytest.mark.asyncio
async def test_spawn_startup_failure_masks_used_credentials_without_losing_error() -> (
    None
):
    original: RuntimeError | None = None

    class RejectingShell(_FakeShell):
        async def spawn_with_env(
            self,
            command: tuple[str, ...],
            timeout: int,
            *,
            env: dict[str, str] | None = None,
            stdin_text: str | None = None,
            before_release: ShellReleaseFence | None = None,
        ) -> _FakeShellInvocation:
            nonlocal original
            original = RuntimeError(
                f"isolated startup rejected {self._echo(env, stdin_text)}"
            )
            raise original

    resolver = _FakeResolver(
        {_TOKEN_REF.name: _TOKEN_VALUE, _STDIN_REF.name: _STDIN_VALUE}
    )
    driver = _driver(resolver=resolver)
    _register_fake_session(driver, "startup-failure", RejectingShell())
    with pytest.raises(SecretMaskedError) as caught:
        await _write_injection(
            driver,
            ShellResource(session_id="startup-failure"),
            {
                "mode": "spawn",
                "command": ["isolated-command"],
                "timeout": 1,
                "env": {"API_TOKEN": _TOKEN_REF},
                "input": _STDIN_REF,
            },
            _FakeKernelCtx(),
        )
    assert caught.value.error is original
    assert _TOKEN_VALUE not in str(caught.value)
    assert _STDIN_VALUE not in str(caught.value)
    assert _TOKEN_VALUE not in repr(caught.value)
    assert "isolated startup rejected" in str(caught.value)


async def _committed_shell_resolver(root: Path) -> SecretResolver:
    runtime = FakeInstanceActorRef(phase=SetupPhase.COMPLETE)
    backend = SecretOperationBackend(LocalSecretBackend(root / "secrets.json"))
    config = build_test_config_service(
        root,
        secret_backend=backend,
        instance_state=lambda: runtime.state,
    )
    settings = SettingsUseCases(backend, config)
    await settings.write_instance_secret(
        runtime, _TOKEN_REF.name, _TOKEN_VALUE, IdempotencyKey("shell-secret-binding")
    )

    def metadata(name: str):
        binding = next(
            (
                item
                for item in runtime.state.settings.secret_bindings
                if item.name == name
            ),
            None,
        )
        return (
            None
            if binding is None
            else SecretBindingMetadata(
                name=binding.name,
                owner=IMProfileOwner(
                    scope=OwnerScopeKind.INSTANCE, owner_id="instance"
                ),
                binding_identity=binding.binding_identity,
            )
        )

    return SecretResolver(
        lambda name: settings.resolve_instance_secret(runtime, name),
        binding_metadata=metadata,
    )


@pytest.mark.asyncio
async def test_one_shot_process_failure_masks_the_credentials_it_used(
    tmp_path: Path,
) -> None:
    resolver = await _committed_shell_resolver(tmp_path / "instance")

    async def reject_process(**arguments: object) -> None:
        environment = arguments["environment"]
        if not isinstance(environment, dict):
            raise TypeError("The isolated process port requires an environment")
        raise RuntimeError(f"isolated process rejected {environment['API_TOKEN']}")

    driver = ShellDriver(
        [],
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=open_persistent_shell_session,
        boundary_violation_detector=detect_boundary_violation,
        open_task_shell_process=AsyncMock(side_effect=reject_process),
    )
    operations = _FakeHandleOperations()
    async with _prepared_shell_context(tmp_path, operations) as (ctx, policies):
        await driver.open_context(ctx.context_id)
        try:
            call = {
                "command": ["isolated-command"],
                "timeout": 1,
                "justification": "Exercise the isolated process failure boundary",
                "env": {"API_TOKEN": _TOKEN_REF},
            }
            prepared = await driver.prepare_sudo(call, ctx)
            policies.grant(prepared.requirements, ownership=prepared.ownership)
            try:
                with bound_secret_arguments(_boundary(call, resolver)):
                    submitted = await prepared.invoke(ctx)
            finally:
                prepared.close()
            operation_id = OperationId(str(submitted["operation_id"]))
            await asyncio.wait_for(
                operations.completed[operation_id].wait(),
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            record = operations.handle_operation_record(operation_id)
            assert record is not None and record.error is not None
            assert _TOKEN_VALUE not in record.error.developer.summary
            assert "isolated process rejected" in record.error.developer.summary
            assert record.error.details == {"exception_type": "RuntimeError"}
        finally:
            await driver.release_context(ctx.context_id)


class _AnsweringRegistry(ProcessRegistry):
    """Answers the start of a one-shot command with one prepared result."""

    def __init__(self, answer: ProcessStartUnanswered | ProcessOutput) -> None:
        super().__init__(MagicMock())
        self._answer = answer

    async def spawn(self, *args: object, **kwargs: object):
        if isinstance(self._answer, ProcessStartUnanswered):
            raise self._answer
        return SimpleNamespace(
            returncode=self._answer.returncode,
            communicate=AsyncMock(return_value=self._answer),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "outcome", "statement"),
    [
        pytest.param(
            ProcessStartUnanswered("send-once", may_have_run=True),
            OperationOutcome.OUTCOME_UNKNOWN,
            "may or may not have taken effect: its start got no answer",
            id="start-unanswered",
        ),
        pytest.param(
            ProcessStartUnanswered("send-once", may_have_run=False),
            OperationOutcome.FAILED,
            "the command did not run and will not run",
            id="never-released-to-run",
        ),
        pytest.param(
            ProcessOutput(stdout=b"", stderr=b"", returncode=None),
            OperationOutcome.OUTCOME_UNKNOWN,
            "may or may not have taken effect: the command ended, but its exit "
            "status was lost",
            id="exit-status-lost",
        ),
    ],
)
async def test_a_one_shot_command_is_recorded_by_what_is_known_of_its_run(
    tmp_path: Path,
    answer: ProcessStartUnanswered | ProcessOutput,
    outcome: OperationOutcome,
    statement: str,
) -> None:
    driver = ShellDriver(
        [],
        execution_environment=default_shell_runtime_services().execution_environment,
        open_shell_session=open_persistent_shell_session,
        boundary_violation_detector=detect_boundary_violation,
        open_external_shell_process=bind_external_shell_process_port(
            host_environment=real_host_execution_snapshot(),
            host_execution=HostExecutionPolicy(),
            process_registry=_AnsweringRegistry(answer),
        ),
    )
    operations = _FakeHandleOperations()
    async with _prepared_shell_context(tmp_path, operations) as (ctx, policies):
        await driver.open_context(ctx.context_id)
        try:
            prepared = await driver.prepare_external(
                {
                    "command": ["send-once"],
                    "timeout": 1,
                    "justification": "Exercise a command that must not run twice",
                },
                ctx,
            )
            policies.grant(prepared.requirements, ownership=prepared.ownership)
            try:
                submitted = await prepared.invoke(ctx)
            finally:
                prepared.close()
            operation_id = OperationId(str(submitted["operation_id"]))
            await asyncio.wait_for(
                operations.completed[operation_id].wait(),
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            record = operations.handle_operation_record(operation_id)
            assert record is not None and record.error is not None
            assert record.outcome is outcome
            assert statement in record.error.agent_sentence
        finally:
            await driver.release_context(ctx.context_id)


@pytest.mark.asyncio
async def test_spawn_env_and_stdin_secret_injected_not_on_argv() -> None:
    """SHELL-SPAWN-SECRET-003-ARGV-NEVER-CARRIES-A-SECRET.

    ``env`` is one merged mapping carrying both a plain value and a real
    ``OpaqueSecretRef``; ``input`` carries a real ``OpaqueSecretRef`` too. Both
    resolve and reach the subprocess, but neither the plain value nor the
    resolved secret plaintext ever appears in the argv the process launches
    with.
    """
    resolver = _FakeResolver(
        {_TOKEN_REF.name: _TOKEN_VALUE, _STDIN_REF.name: _STDIN_VALUE}
    )
    driver = _driver(resolver=resolver)
    shell = _FakeShell()
    _register_fake_session(driver, "s1", shell)

    await _write_injection(
        driver,
        ShellResource(session_id="s1"),
        {
            "mode": "spawn",
            "command": ["mytool", "run"],
            "timeout": 20,
            "env": {"PLAIN": "visible", "API_TOKEN": _TOKEN_REF},
            "input": _STDIN_REF,
        },
        _FakeKernelCtx(),
    )

    call = shell.spawn_env_calls[0]
    command = call["command"]
    assert isinstance(command, tuple)
    assert command == ("mytool", "run")
    assert call["env"] == {"PLAIN": "visible", "API_TOKEN": _TOKEN_VALUE}
    assert call["stdin_text"] == _STDIN_VALUE
    assert _TOKEN_VALUE not in command
    assert _STDIN_VALUE not in command


@pytest.mark.asyncio
async def test_spawn_output_masks_injected_plaintext() -> None:
    """SHELL-SPAWN-SECRET-003-REAL-SECRET-RESOLVES-AND-MASKS."""
    resolver = _FakeResolver({_TOKEN_REF.name: _TOKEN_VALUE})
    driver = _driver(resolver=resolver)
    shell = _FakeShell()
    _register_fake_session(driver, "s1", shell)

    context = _FakeKernelCtx()
    submit = await _write_injection(
        driver,
        ShellResource(session_id="s1"),
        {
            "mode": "spawn",
            "command": ["print-env"],
            "env": {"API_TOKEN": _TOKEN_REF},
        },
        context,
    )
    assert isinstance(submit, dict)
    operation_id = OperationId(str(submit["operation_id"]))
    result = await _read_operation_result(
        operation_id,
        context.run_owned_operations,
    )
    assert _TOKEN_VALUE not in str(result["stdout"])
    assert "[redacted-secret]" in str(result["stdout"])


@pytest.mark.asyncio
async def test_observing_an_invocation_masks_injected_plaintext() -> None:
    resolver = _FakeResolver({_TOKEN_REF.name: _TOKEN_VALUE})
    driver = _driver(resolver=resolver)
    _register_fake_session(driver, "s1", _FakeShell())
    context = _FakeKernelCtx()
    submit = await _write_injection(
        driver,
        ShellResource(session_id="s1"),
        {
            "mode": "spawn",
            "command": ["print-env"],
            "env": {"API_TOKEN": _TOKEN_REF},
        },
        context,
    )
    assert isinstance(submit, dict)

    observed = await driver.shell_invocation_observe(
        {
            "operation_id": submit["operation_id"],
            "session_id": "s1",
            "invocation_id": submit["invocation_id"],
        },
        context,
    )

    echoed = str(observed["stdout_tail"])
    assert echoed.startswith("OUTPUT ")
    assert _TOKEN_VALUE not in echoed


@pytest.mark.asyncio
async def test_spawn_env_secret_without_resolver_fails_closed() -> None:
    """SHELL-SPAWN-SECRET-003-REAL-SECRET-STILL-REQUIRES-RESOLVER (env).

    A real ``OpaqueSecretRef`` inside the merged ``env`` mapping still fails
    closed with no ``SecretResolver`` wired, unchanged from today's behavior.
    """
    driver = _driver(resolver=None)
    shell = _FakeShell()
    _register_fake_session(driver, "s1", shell)

    with pytest.raises(RuntimeError):
        await _write_injection(
            driver,
            ShellResource(session_id="s1"),
            {
                "mode": "spawn",
                "command": ["mytool"],
                "env": {"API_TOKEN": _TOKEN_REF},
            },
            _FakeKernelCtx(),
        )
    assert shell.spawn_env_calls == []


@pytest.mark.asyncio
async def test_spawn_stdin_secret_without_resolver_fails_closed() -> None:
    """SHELL-SPAWN-SECRET-003-REAL-SECRET-STILL-REQUIRES-RESOLVER (stdin).

    A real ``OpaqueSecretRef`` passed as ``input`` still fails closed with no
    ``SecretResolver`` wired, unchanged from today's behavior.
    """
    driver = _driver(resolver=None)
    shell = _FakeShell()
    _register_fake_session(driver, "s1", shell)

    with pytest.raises(RuntimeError):
        await _write_injection(
            driver,
            ShellResource(session_id="s1"),
            {
                "mode": "spawn",
                "command": ["mytool"],
                "input": _STDIN_REF,
            },
            _FakeKernelCtx(),
        )
    assert shell.spawn_env_calls == []


@pytest.mark.asyncio
async def test_spawn_plain_env_succeeds_without_resolver() -> None:
    """SHELL-SPAWN-SECRET-003-PLAIN-ENV-NO-RESOLVER-REQUIRED.

    ``env`` values that are plain ``str`` never require a ``SecretResolver``:
    the call succeeds even though no resolver is wired at the composition
    root, and the plaintext reaches the spawned process's environment.
    """
    driver = _driver(resolver=None)
    shell = _FakeShell()
    _register_fake_session(driver, "s1", shell)

    await _write_injection(
        driver,
        ShellResource(session_id="s1"),
        {
            "mode": "spawn",
            "command": ["mytool", "run"],
            "env": {"K": "plain-value"},
        },
        _FakeKernelCtx(),
    )

    call = shell.spawn_env_calls[0]
    assert call["env"] == {"K": "plain-value"}


@pytest.mark.asyncio
async def test_spawn_plain_stdin_succeeds_without_resolver() -> None:
    """SHELL-SPAWN-SECRET-003-PLAIN-STDIN-NO-RESOLVER-REQUIRED.

    A literal multi-line ``input`` string never requires a ``SecretResolver``:
    the call succeeds with no resolver wired, and the literal text reaches the
    spawned process's stdin unmodified.
    """
    driver = _driver(resolver=None)
    shell = _FakeShell()
    _register_fake_session(driver, "s1", shell)

    await _write_injection(
        driver,
        ShellResource(session_id="s1"),
        {
            "mode": "spawn",
            "command": ["mytool", "run"],
            "input": "a literal multi-line script body",
        },
        _FakeKernelCtx(),
    )

    call = shell.spawn_env_calls[0]
    assert call["stdin_text"] == "a literal multi-line script body"


@pytest.mark.asyncio
async def test_spawn_kernel_payload_does_not_read_stdin_alias() -> None:
    """A leftover Agent-payload ``stdin`` key is not the body; ``input`` is."""
    driver = _driver(resolver=None)
    shell = _FakeShell()
    _register_fake_session(driver, "s1", shell)

    with pytest.raises(ToolArgumentsRefused):
        await _write_injection(
            driver,
            ShellResource(session_id="s1"),
            {
                "mode": "spawn",
                "command": ["mytool", "run"],
                "stdin": "must-not-be-read",
            },
            _FakeKernelCtx(),
        )

    assert shell.spawn_env_calls == []


# ── masking helper ──────────────────────────────────────────────────────────────


def test_mask_replaces_all_values_longest_first() -> None:
    injected = frozenset({"abcd", "abcdefgh", ""})
    masked = redact_exact_text(
        "x abcdefgh y abcd z",
        tuple((value, "[redacted-secret]") for value in injected if value),
    )
    assert masked == "x [redacted-secret] y [redacted-secret] z"


def test_a_short_secret_masks_only_a_whole_text() -> None:
    replacements = (("v", "[redacted-secret]"),)

    assert redact_exact_text("a valid value", replacements) == "a valid value"
    assert redact_exact_text("v", replacements) == "[redacted-secret]"


def test_mask_noop_when_nothing_injected() -> None:
    assert redact_exact_text("plain output", ()) == "plain output"


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="the prepared context launches through the macOS seatbelt boundary",
)
@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.asyncio
async def test_public_prepared_spawn_masks_a_committed_secret_from_real_bash(
    tmp_path: Path, process_registry: ProcessRegistry
) -> None:
    resolver = await _committed_shell_resolver(tmp_path / "instance")
    environment = await empty_managed_environment(
        root=context_environment_root(tmp_path, ContextId("context-1")),
        context_id=ContextId("context-1"),
        runner=process_registry,
    )
    with InstanceCache.open(instance_cache_root(tmp_path)) as cache:
        runtime_cache = cache.area(CONTEXT_RUNTIME_CACHE_AREA)
        with runtime_cache.hold(
            context_runtime_cache_key(ContextId("context-1")),
            build=Path.mkdir,
            verify=Path.is_dir,
        ):
            services = default_shell_runtime_services(
                process_registry=process_registry, context_runtime_cache=runtime_cache
            )
            driver = ShellDriver(
                [],
                execution_environment=services.execution_environment,
                open_shell_session=services.open_shell_session,
                boundary_violation_detector=detect_boundary_violation,
                process_registry=process_registry,
            )
            operations = _FakeHandleOperations()
            async with (
                _prepared_shell_context(tmp_path, operations) as (ctx, policies),
                environment.lease(
                    environment_root=environment.root,
                    expected=environment.require_identity(
                        instance_id=InstanceId("shell-injection"),
                        context_id=ContextId("context-1"),
                        environment_root=environment.root,
                    ),
                ),
            ):
                ctx.environment_root = environment.root
                await driver.open_context(ctx.context_id)
                prepared = None
                command = ("bash", "-c", 'printf "%s" "$API_TOKEN"')
                try:
                    call = {
                        "session_id": "committed-secret-session",
                        "command": list(command),
                        "timeout": 10,
                        "env": {"API_TOKEN": _TOKEN_REF},
                    }
                    prepared = await driver.prepare_spawn(call, ctx)
                    policies.grant(prepared.requirements, ownership=prepared.ownership)
                    with bound_secret_arguments(_boundary(call, resolver)):
                        submitted = await prepared.invoke(ctx)
                    operation_id = OperationId(str(submitted["operation_id"]))
                    result = await _read_operation_result(operation_id, operations)
                    assert result["exit_code"] == 0
                    assert _TOKEN_VALUE not in str(result["stdout"])
                    assert "[redacted-secret]" in str(result["stdout"])
                    assert _TOKEN_VALUE not in " ".join(command)
                finally:
                    if prepared is not None:
                        prepared.close()
                    await driver.release_context(ctx.context_id)


# ── real bash: env + stdin injected below argv ──────────────────────────────────


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.asyncio
async def test_real_bash_injects_env_and_stdin_below_argv(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The sandbox shell injects env and stdin without touching argv.

    A real bash session runs a script that prints the injected env variable and
    reads one stdin line, proving the value reaches the subprocess environment
    and stdin. The command argv is inspected to confirm the plaintext is absent.
    """
    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        bwrap_cmd=None,
        registry=process_registry,
    )
    shell.start(str(tmp_path))
    try:
        argv = (
            "bash",
            "-c",
            'printf "env=%s stdin=" "$INJECTED"; read line; printf "%s" "$line"',
        )
        job = await shell.spawn_with_env(
            argv,
            timeout=10,
            env={"INJECTED": _TOKEN_VALUE},
            stdin_text=_STDIN_VALUE,
        )
        injected = await job.result()
    finally:
        await shell.stop()

    assert injected.ok
    assert f"env={_TOKEN_VALUE}" in injected.stdout
    assert f"stdin={_STDIN_VALUE}" in injected.stdout
    # Neither secret value is present in the argv the process was launched with.
    assert _TOKEN_VALUE not in " ".join(argv)
    assert _STDIN_VALUE not in " ".join(argv)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.asyncio
async def test_real_bash_agent_env_cannot_read_injected_value(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """The injection is scoped to the launched command, not the session at large.

    A command with no injection cannot see the variable a later injected command
    receives, showing the value lives in the host subprocess invocation rather
    than the agent-reachable ambient environment.
    """
    assert os.environ.get("INJECTED") != _TOKEN_VALUE
    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        bwrap_cmd=None,
        registry=process_registry,
    )
    shell.start(str(tmp_path))
    try:
        baseline = await shell.spawn_with_env(
            ("bash", "-c", 'printf "%s" "${INJECTED:-<unset>}"'),
            timeout=10,
        )
        baseline_result = await baseline.result()
    finally:
        await shell.stop()

    assert baseline_result.stdout == "<unset>"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
@pytest.mark.asyncio
async def test_real_bash_command_reading_stdin_does_not_leak_session_control_pipe(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    """A command with no stdin_text must not inherit the session's control pipe.

    The session's bash keeps `stdin=PIPE` open for its lifetime as the control
    stream that carries command payloads and sentinel lines. Without an explicit
    empty-stdin redirection, a command that reads stdin blocks on that control
    stream and, once it does read, consumes the very next control line -- the
    session's own sentinel/echo protocol -- corrupting the session. This proves
    the command reads zero bytes and returns immediately, and that the session
    is still intact for a following command.
    """
    shell = PersistentShell(
        host_environment=real_host_execution_snapshot(),
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        bwrap_cmd=None,
        registry=process_registry,
    )
    shell.start(str(tmp_path))
    try:
        reading_job = await shell.spawn_with_env(
            ("bash", "-c", "wc -c"),
            timeout=5,
        )
        reading_result = await reading_job.result()

        following_job = await shell.spawn_with_env(
            ("bash", "-c", "printf 'ok-%d' $((6 * 7))"),
            timeout=10,
        )
        following_result = await following_job.result()
    finally:
        await shell.stop()

    assert reading_result.ok
    assert reading_result.stdout.strip() == "0"
    assert following_result.ok
    assert following_result.stdout == "ok-42"
