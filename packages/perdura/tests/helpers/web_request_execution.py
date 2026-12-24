"""Registered Web request preparation with real native state and current policy.

Only HTTP transport is replaceable. Native operation admission, secret records,
filesystem capabilities and every permission decision use production authorities.
"""

import asyncio
import json
import math
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import httpx
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    HandleWorkResult,
    HandleWorkTimedOut,
    PreparedHandleWork,
)
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpAccess,
    NetworkHttpRequestHead,
    TaskEgressUpstreamProxy,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    RecordedSyscallSuccess,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    operation_failure,
    recorded_outcome_kind,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    MessageAuthority,
)
from perdura.abi.plugin.host_egress import http_destination
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.secret_boundary import bound_secret_arguments
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.plugin.context_package_materialization import (
    ContextPluginRuntimeView,
)
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.infra.runtime.effects.running import (
    EffectCall,
    EffectRow,
    HandedOver,
    RunningEffects,
)
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import (
    InstanceSecretBinding,
    InstanceSettingsState,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    PositionedMessage,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    OperationEnd,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    RecordSyscallSuccess,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.builtin.web.driver import WebDownloadDriver, WebRequestDriver
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SecretName,
)
from pydantic import TypeAdapter

from helpers.builtin_plugins import builtin_implementations, builtin_registry
from helpers.instance_rows import instance_rows
from helpers.live_code_run import CODE_RUN, code_executor
from helpers.native_filesystem_views import (
    HeldViewLookup,
    acquired_native_filesystem_view,
)
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.native_work import with_code
from helpers.network_egress import TransportBackedEgress
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS


@dataclass
class NativeWebContexts:
    """Context-ID reads are distinct from admission's validated ContextCaller."""

    boundary: NativeRunOperationBoundary

    def resident_state(self, context_id: ContextId) -> ContextState:
        return self.boundary.resident_state(context_id)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        self.boundary.coordinator.require_held()
        return self.resident_state(context_id)

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self.boundary.subscribe(context_id)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.boundary.get_message(context_id, message_id)

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        raise AssertionError(
            "Immediate Web operations do not query durable command receipts"
        )


class _WebBuiltinMaterializer:
    """The real standard-plugin registry, with no additional Context packages."""

    def __init__(self):
        dispatcher = VFSDispatcher()
        self.view = ContextPluginRuntimeView(
            builtin_registry(),
            RuntimeDriverRegistry(dispatcher, browser_driver=None),
            dispatcher,
            (),
        )

    async def ensure(self, configuration: ResolvedContext) -> None:
        if any(plugin.binding is not None for plugin in configuration.plugins):
            raise ValueError(
                "Web fixture does not materialize additional Context packages"
            )

    def runtime_for(self, configuration: ResolvedContext) -> ContextPluginRuntimeView:
        return self.view

    async def release_run(
        self, configuration: ResolvedContext, context_id: ContextId, run_id: RunId
    ) -> None:
        await self.view.driver_registry.release_run(context_id, run_id)

    async def release_views(self, context_id: ContextId) -> None:
        await self.view.driver_registry.release_context(context_id)


def native_web_configurations(
    boundary: NativeRunOperationBoundary,
) -> ContextRuntimeQueries:
    """Resolve current native records and exact registered syscall secret metadata."""
    return ContextRuntimeQueries(
        NativeWebContexts(boundary),
        coordinator=boundary.coordinator,
        defaults=ExecutionSettings(),
        materializer=_WebBuiltinMaterializer(),
    )


class AuthorizedTransportEgress(NetworkEgressPort):
    """A recording transport behind the same canonical admission as real egress."""

    def __init__(
        self, transport: httpx.AsyncBaseTransport, admission: NetworkPermissionAdmission
    ):
        self.transport = transport
        self.authority = TaskEgressAuthority(
            admission=admission,
            instance_id=LOCAL_INSTANCE_ID,
        )

    @property
    def policy(self):
        return self.authority.policy

    def with_admission(
        self, admission: NetworkPermissionAdmission
    ) -> NetworkEgressPort:
        return AuthorizedTransportEgress(self.transport, admission)

    async def authorize(self, destination: NetworkDestinationRequirement):
        await self.authority.authorize(destination)

    @asynccontextmanager
    async def open_http(self, head: NetworkHttpRequestHead, body: AsyncIterator[bytes]):
        await self.authority.authorize(
            http_destination(head.url),
            level=PermissionLevel.READ
            if head.access is NetworkHttpAccess.READ
            else PermissionLevel.READ_WRITE,
        )
        async with TransportBackedEgress(self.transport).open_http(
            head, body
        ) as exchange:
            yield exchange

    def open_tcp(self, destination: NetworkDestinationRequirement):
        # This fixture replaces HTTP only. Raw connections retain real authority.
        return self.authority.open_tcp(destination)


@dataclass(frozen=True)
class _EffectContexts:
    """The one Context of the fixture, as the running effects write to it."""

    boundary: NativeRunOperationBoundary

    def resident_state(self, context_id: ContextId) -> ContextState:
        return self.boundary.resident_state(context_id)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        self.resident_state(context_id)
        return await self.boundary.family.submit(command)


@dataclass(frozen=True)
class _BegunWork(VFSDispatcher):
    """Finishes work the fixture has begun, as the dispatcher finishes its own."""

    work: HandleWork
    seconds: float | None

    async def dispatch(
        self,
        request: SyscallRequest,
        ctx: StepKernelCtx,
        entry: EffectEntry | None = None,
    ) -> SyscallResult:
        with anyio.move_on_after(math.inf if self.seconds is None else self.seconds):
            value = await self.work.run()
            if isinstance(value, HandleWorkResult):
                value = value.value
            return SyscallResult(value=value)
        raise HandleWorkTimedOut(
            self.seconds or 0.0,
            None
            if self.work.stopped is None
            else self.work.stopped(OperationOutcome.TIMED_OUT),
        )


@dataclass
class WebRequestExecution:
    boundary: NativeRunOperationBoundary
    ctx: LiveStepKernelContext
    driver: WebRequestDriver | WebDownloadDriver
    prepared: PreparedEffectPort
    tool_name: str = ""
    arguments: JsonObject | None = None
    secret_requirements: tuple[PermissionRequirement, ...] = ()
    """What the boundary derives for the fixture's stored secrets."""
    operation_id: OperationId | None = None
    rule_sequence: int = 0
    effects: RunningEffects = field(default_factory=RunningEffects)

    def grant(
        self, *requirements: PermissionRequirement, level: PermissionLevel | None = None
    ):
        record = self.boundary.state.record
        replaced = {requirement.object for requirement in requirements}
        rules = tuple(
            rule
            for rule in record.declarations.permissions.rules
            if rule.object not in replaced
        )
        offset = self.rule_sequence
        self.rule_sequence += len(requirements)
        added = tuple(
            ObjectPermissionRule(
                id=f"web-fixture-rule-{offset + index}",
                object=requirement.object,
                level=requirement.level if level is None else level,
                lifetime=PermissionRuleLifetime.CONTINUING,
                owner_context_id=record.context_id,
                provenance=PermissionRuleProvenance.OPERATOR_EDIT,
            )
            for index, requirement in enumerate(requirements)
        )
        self.boundary.state = self.boundary.state.model_copy(
            update={
                "record": record.model_copy(
                    update={
                        "revision": record.revision + 1,
                        "declarations": record.declarations.model_copy(
                            update={
                                "permissions": PermissionConfiguration(
                                    rules=(*rules, *added)
                                )
                            }
                        ),
                    }
                )
            }
        )

    async def command_context(
        self, name: str, arguments: JsonObject, *, successor: bool = False
    ) -> LiveStepKernelContext:
        """Record the next call, of the same code or of code that starts now."""
        previous = self.ctx.run_owned_operations
        if successor:
            self.boundary.state = with_code(
                self.boundary.state,
                code_run_id=CodeRunId("later-code"),
                claim_id=MessageId("later-code-claim"),
                at=15,
            )
        origin = CodeRunOperationOrigin(
            claim_message_id=self.boundary.state.code_runs.running[-1].claim_id
        )
        operation_id = OperationId(
            f"web-fixture-next:{len(self.boundary.state.operations.operations)}"
        )
        request = SyscallRequest(
            name=SyscallName(name),
            result_authority=MessageAuthority.RUNTIME,
            arguments=arguments,
        )
        await self.boundary.family.submit(
            Command(
                command_id=CommandId(f"{operation_id}:request"),
                name=RECORD_SYSCALL_REQUEST,
                data=RecordSyscallRequest(
                    host_handle_source_operation_id=None,
                    context_id=self.ctx.context_id,
                    run_id=None,
                    operation_id=operation_id,
                    origin=origin,
                    request=request,
                    message_id=MessageId(f"{operation_id}:requested"),
                    occurred_at=OccurredAt(16),
                    deadline_at=None,
                ),
            )
        )
        await self.boundary.family.submit(
            Command(
                command_id=CommandId(f"{operation_id}:execute"),
                name=RECORD_SYSCALL_EXECUTION_STARTED,
                data=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=MessageId(f"{operation_id}:executing"),
                    occurred_at=OccurredAt(17),
                ),
            )
        )
        executor = replace(
            previous,
            operation_id=operation_id,
            operation_origin=origin,
        )
        self.ctx = replace(
            self.ctx,
            operation_id=operation_id,
            operation_origin=origin,
            request=request,
            run_owned_operations=executor,
        )
        return self.ctx

    async def start(self):
        if isinstance(self.prepared, PreparedHandleWork):
            return await self._start_handle_work(self.prepared)
        await self.ctx.require_permissions(
            self.prepared.requirements,
            ownership=self.prepared.ownership,
            refusal_aliases=self.prepared.refusal_aliases,
        )
        await self.boundary.family.submit(
            Command(
                command_id=CommandId("web-fixture-source-started"),
                name=RECORD_SYSCALL_EXECUTION_STARTED,
                data=RecordSyscallExecutionStarted(
                    operation_id=self.ctx.operation_id,
                    message_id=MessageId("web-fixture-source-executing"),
                    occurred_at=OccurredAt(10),
                ),
            )
        )
        # The dispatcher resolves declared secret inputs once, before the
        # provider runs; this fixture drives the same production port.
        resolved = (
            await self.ctx.run_owned_operations.resolve_secret_inputs(
                self.tool_name, self.arguments
            )
            if self.arguments is not None
            else None
        )
        with bound_secret_arguments(resolved):
            receipt = await self.prepared.invoke(self.ctx)
        if isinstance(receipt, SyscallResult):
            receipt = receipt.value
        if not isinstance(receipt, dict) or not isinstance(
            receipt.get("operation_id"), str
        ):
            raise TypeError("Registered Web request did not return its Handle receipt")
        self.operation_id = OperationId(receipt["operation_id"])
        await self.boundary.family.submit(
            Command(
                command_id=CommandId("web-fixture-source-settled"),
                name=RECORD_SYSCALL_SUCCESS,
                data=RecordSyscallSuccess(
                    operation_id=self.ctx.operation_id,
                    message_id=MessageId("web-fixture-source-result"),
                    occurred_at=OccurredAt(11),
                    result=SyscallResult(value=receipt),
                ),
            )
        )
        return receipt

    async def _start_handle_work(self, prepared: PreparedHandleWork) -> JsonObject:
        """Run the call as the runtime does: its Operation becomes its Handle.

        A refusal before the Handle is raised here; the work's own end is
        recorded on the Operation and read with `result`.
        """

        begin = prepared.begin
        if begin is None:
            raise TypeError("A web request begins at once")
        operation_id, request = self.ctx.operation_id, self.ctx.request

        async def body(entry: EffectEntry) -> OperationEnd:
            await self.ctx.require_permissions(
                prepared.requirements,
                ownership=prepared.ownership,
                refusal_aliases=prepared.refusal_aliases,
            )
            resolved = (
                None
                if self.arguments is None
                else await self.ctx.run_owned_operations.resolve_secret_inputs(
                    self.tool_name, self.arguments
                )
            )
            await entry.start(prepared)
            with bound_secret_arguments(resolved):
                work = await begin(self.ctx)
                entry.hand_over(work)
                outcome = await DriverCall(
                    _BegunWork(work, prepared.timeout_seconds), self.ctx
                ).run(request, operation_id=operation_id, entry=entry)
            if isinstance(outcome, RecordedSyscallSuccess):
                return OperationEnd(
                    outcome=OperationOutcome.SUCCEEDED, result=outcome.result
                )
            return OperationEnd(
                outcome=recorded_outcome_kind(outcome), error=outcome.error
            )

        row = EffectRow(
            _EffectContexts(self.boundary),
            self.ctx.context_id,
            operation_id,
            request=None,
            clock=lambda: OccurredAt(10),
            admit=lambda _state, _operation: None,
        )
        answer = await self.effects.run(EffectCall(row, body))
        self.operation_id = operation_id
        if not isinstance(answer, HandedOver):
            raise TypeError("A web request ended without its Handle")
        return answer.handle

    async def result(self):
        if self.operation_id is None:
            await self.start()
        operation_id = self.operation_id
        if operation_id is None:
            raise ValueError("Web request has no admitted native operation")
        # Completion itself is production HandleCompletionTasks committing through
        # the real native boundary. No background task is invoked or read directly.
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                record = self.boundary.state.operations.require(operation_id)
                if record.outcome is not None:
                    if record.error is not None:
                        raise operation_failure(record.outcome, record.error)
                    if record.result is None:
                        raise ValueError(
                            "Successful Web transfer has no recorded result"
                        )
                    return record.result.value
                await asyncio.sleep(0.001)


@asynccontextmanager
async def web_request_execution(
    root: Path,
    arguments: JsonObject,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    secrets: Mapping[str, str] | None = None,
    requirements: tuple[PermissionRequirement, ...] = (),
    grant_prepared: bool = True,
    download: bool = False,
    isolation_released: bool = False,
    upstream_proxy: TaskEgressUpstreamProxy | None = None,
):
    root.mkdir(parents=True, exist_ok=True)
    private = root / ".perdura"
    private.mkdir(exist_ok=True)
    boundary = NativeRunOperationBoundary(root)
    recorded_arguments = TypeAdapter(JsonObject).validate_json(json.dumps(arguments))
    operation = "web.download" if download else "web.request"
    executor = code_executor(
        boundary,
        operation,
        recorded_arguments,
        operation_id=OperationId("web-request-source"),
        phase=OperationPhase.REQUEST_COMMITTED,
    )
    projection = executor.services.filesystem_projection.model_copy(
        update={"shared_root": private}
    )
    bindings = {}
    records = []
    for name, value in (secrets or {}).items():
        key = SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.INSTANCE,
            owner_id=str(LOCAL_INSTANCE_ID),
            name=name,
        )
        command_id = CommandId("web-fixture-secret-" + name)
        revision = executor.secret_backend.set(command_id, key, value)
        identity = derive_secret_binding_id(command_id, SecretName(name))
        records.append(
            InstanceSecretBinding(
                name=SecretName(name),
                binding_identity=identity,
                revision=revision,
            )
        )
        bindings[name] = SecretBindingMetadata(
            name=SecretName(name),
            owner=IMProfileOwner.instance(),
            binding_identity=identity,
        )
    instance = instance_rows(
        settings=InstanceSettingsState(secret_bindings=tuple(records))
    )

    executor = replace(
        executor,
        contexts=NativeWebContexts(boundary),
        services=replace(
            executor.services,
            filesystem_projection=projection,
            instance_state=lambda: instance,
            configurations=native_web_configurations(boundary),
        ),
    )

    def reject_values():
        raise AssertionError("Web preparation must not project credential values")

    service = ProjectedRuntimeConfigService(
        payload={}, secret_value_reader=reject_values, secret_bindings=bindings
    )

    async def runtime_config(plugin):
        if plugin != "tool-web":
            raise ValueError("Web fixture has no unrelated plugin configuration")
        return service

    @asynccontextmanager
    async def policy():
        yield CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=executor.context_id,
            goal_epoch=boundary.state.record.permission_goal_epoch,
            lineage=ContextLineage(nodes=(boundary.state.record,)),
        )

    def reject_process_launch(current: CurrentFilePolicy) -> ExecutionFilesystemPlan:
        raise AssertionError("Web transfer fixture cannot launch a process")

    async with acquired_native_filesystem_view(
        bindings=projection.source_bindings(LOCAL_INSTANCE_ID, resolve=Path.resolve),
        ownership=projection.ownership(LOCAL_INSTANCE_ID, resolve=Path.resolve),
        instance_id=LOCAL_INSTANCE_ID,
        context_id=executor.context_id,
        run_id=boundary.template.run_id,
        code_runs=True,
    ) as view:
        sources = view.code_run_sources
        if sources is None:
            raise ValueError("Web fixture requires the source its CodeRun holds")
        ctx = LiveStepKernelContext(
            context_id=executor.context_id,
            workspace_context_id=None,
            context_lineage=(executor.context_id,),
            run_id=None,
            step_id=None,
            operation_id=executor.operation_id,
            operation_origin=executor.operation_origin,
            request=boundary.state.operations.require(executor.operation_id).request,
            workdir=root,
            private_root=private,
            filesystem_projection=projection,
            filesystem_views=HeldViewLookup(view),
            file_policy_resolver=policy,
            execution_profile_resolver=reject_process_launch,
            runtime_root=root / "runtime",
            environment_root=root / "environment",
            media_inputs_root=root / "media",
            shared_dir=None,
            settings=resolve_context(
                ContextLineage(nodes=(boundary.state.record,))
            ).settings,
            effective_sandbox_profile=executor.services.sandbox_profile,
            process_boundary_resolver=lambda: SHARED_LOOPBACK_BOUNDARY,
            pending_signals=frozenset(),
            runtime_config_resolver=runtime_config,
            memory_runtime_resolver=MagicMock(),
            run_owned_operations=executor,
            context_operations=MagicMock(),
            live_permissions=executor.services.live_permissions,
            gateway_sessions=MagicMock(),
            email_connections=MagicMock(),
            email_operations=MagicMock(),
            im_operations=MagicMock(),
            network_egress=TaskEgressAuthority(
                admission=executor,
                isolation_released=isolation_released,
                upstream_proxy=upstream_proxy,
            )
            if transport is None
            else AuthorizedTransportEgress(transport, executor),
            deadline=executor.deadline_factory(),
        )
        driver = (
            WebDownloadDriver()
            if download
            else WebRequestDriver(implementations=builtin_implementations("tool-web"))
        )
        if isinstance(driver, WebDownloadDriver):
            await driver.open_context(ctx.context_id)
        prepared = None
        effects = RunningEffects()
        try:
            registration = next(item for item in driver.ops() if item.name == operation)
            if registration.prepare is None:
                raise ValueError("Registered Web request has no preparation")
            # A download retains its directory while the calling CodeRun lives.
            with sources.held_for(CODE_RUN):
                prepared = await registration.prepare(arguments, ctx)
                peer = WebRequestExecution(
                    boundary,
                    ctx,
                    driver,
                    prepared,
                    tool_name=operation,
                    arguments=arguments,
                    effects=effects,
                )
                if grant_prepared:
                    peer.grant(*prepared.requirements)
                if requirements:
                    peer.grant(*requirements)
                yield peer
        finally:
            try:
                await effects.release_context(ctx.context_id)
                if prepared is not None:
                    prepared.close()
            finally:
                await driver.shutdown()
