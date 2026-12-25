"""Registered Web request preparation on the rows of one stored Context.

Only HTTP transport is replaceable. Operation admission, secret records,
filesystem capabilities and every permission decision use production authorities.
"""

import asyncio
import json
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock

import httpx
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.handle_work import (
    EffectEntry,
    HandleWork,
    PreparedHandleWork,
)
from perdura.abi.execution.network import TaskEgressUpstreamProxy
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    RecordedSyscallSuccess,
    SyscallRequest,
    SyscallResult,
    operation_failure,
    recorded_outcome_kind,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import PreparedEffectPort
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.plugin.secret_boundary import bound_secret_arguments
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.infra.runtime.effects.running import (
    EffectCall,
    EffectRow,
    HandedOver,
    RunningEffects,
)
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.resolution import resolve_context
from perdura.kernel.context.rows import context_record
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import (
    InstanceSecretBinding,
    InstanceSettingsState,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallExecutionStarted,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher, finished_work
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

from helpers.builtin_plugins import builtin_implementations
from helpers.code_call_operations import CodeCallContext, open_code_call_context
from helpers.instance_rows import instance_rows
from helpers.native_filesystem_views import (
    HeldViewLookup,
    acquired_native_filesystem_view,
)
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.stored_context import StoredContext
from helpers.web_request_execution import (
    AuthorizedTransportEgress,
    _WebBuiltinMaterializer,
)


@dataclass(frozen=True)
class _EffectContexts:
    """The one stored Context, as the running effects write to it."""

    context: CodeCallContext

    async def read[AnswerT](self, context_id: ContextId, question: object) -> AnswerT:
        return await self.context.held.read(context_id, question)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        return await StoredContext.submit(self.context.held, context_id, command)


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
        if entry is None:
            raise TypeError("Begun work is finished under the entry of its call")
        return await finished_work(self.work, self.seconds, entry)


@dataclass
class WebRequestExecution:
    context: CodeCallContext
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

    async def record_of(self, operation_id: OperationId) -> NativeOperationRecord:
        return await self.context.held.call(operation_id)

    async def grant(
        self, *requirements: PermissionRequirement, level: PermissionLevel | None = None
    ) -> None:
        record = await self.context.rows(context_record)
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
        await self.context.held.permits(*rules, *added)

    async def command_context(
        self, name: str, arguments: JsonObject, *, successor: bool = False
    ) -> LiveStepKernelContext:
        """Record the next call, of the same code or of code that starts now."""

        if successor:
            self.context.claim = await self.context.held.runs(
                "later-code", self.context.inference, turn=1
            )
        call = await self.context.records_call(
            name, arguments, phase=OperationPhase.EXECUTING
        )
        executor = replace(
            self.ctx.run_owned_operations,
            operation_id=call.operation_id,
            operation_origin=call.origin,
        )
        self.ctx = replace(
            self.ctx,
            operation_id=call.operation_id,
            operation_origin=call.origin,
            request=call.request,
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
        source = self.ctx.operation_id
        at = OccurredAt(self.context.held.time)
        await self.context.held.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=source,
                occurred_at=at,
                started=RecordSyscallExecutionStarted(
                    operation_id=source,
                    message_id=MessageId("web-fixture-source-executing"),
                    occurred_at=at,
                ),
            ),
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
        at = OccurredAt(self.context.held.time)
        await self.context.held.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=source,
                occurred_at=at,
                end=OperationEnd(
                    outcome=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=receipt),
                ),
                end_message_id=MessageId("web-fixture-source-result"),
            ),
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
            _EffectContexts(self.context),
            self.ctx.context_id,
            operation_id,
            request=None,
            clock=lambda: OccurredAt(self.context.held.time),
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
        # Completion itself is production handle completion committing to the
        # stored Context. No background task is invoked or read directly.
        async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while True:
                record = await self.record_of(operation_id)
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
    # The store stays apart from the tree whose directories a test swaps.
    state = TemporaryDirectory()
    context = await open_code_call_context(Path(state.name))
    context.root = private
    operation = "web.download" if download else "web.request"
    source = await context.records_call(
        operation,
        TypeAdapter(JsonObject).validate_json(json.dumps(arguments)),
    )
    context_id = context.context_id
    projection = ContextFilesystemProjection(
        context_id=context_id,
        run_id=None,
        workdir=root,
        workspace_access=FileAccess.READ_WRITE,
        shared_root=private,
        user_root=root,
        workspace_namespace=FilesystemNamespace.HOST,
        user_namespace=FilesystemNamespace.HOST,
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
        revision = context.backend.set(command_id, key, value)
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
    configurations = ContextRuntimeQueries(
        context,
        coordinator=context.coordinator,
        defaults=ExecutionSettings(),
        materializer=_WebBuiltinMaterializer(),
    )
    executor = context.executor(
        source,
        services={
            "filesystem_projection": projection,
            "instance_state": lambda: instance,
            "configurations": configurations,
            "sandbox_profile": MagicMock(),
        },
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
        lineage = await context.lineage(context_id)
        yield CurrentFilePolicy(
            instance_id=LOCAL_INSTANCE_ID,
            context_id=context_id,
            goal_epoch=lineage.nodes[-1].permission_goal_epoch,
            lineage=lineage,
        )

    def reject_process_launch(current: CurrentFilePolicy) -> ExecutionFilesystemPlan:
        raise AssertionError("Web transfer fixture cannot launch a process")

    lineage = await context.lineage(context_id)
    async with acquired_native_filesystem_view(
        bindings=projection.source_bindings(LOCAL_INSTANCE_ID, resolve=Path.resolve),
        ownership=projection.ownership(LOCAL_INSTANCE_ID, resolve=Path.resolve),
        instance_id=LOCAL_INSTANCE_ID,
        context_id=context_id,
        run_id=RunId("web-code"),
        code_runs=True,
    ) as view:
        sources = view.code_run_sources
        if sources is None:
            raise ValueError("Web fixture requires the source its CodeRun holds")
        ctx = LiveStepKernelContext(
            context_id=context_id,
            workspace_context_id=None,
            context_lineage=(context_id,),
            run_id=None,
            step_id=None,
            operation_id=executor.operation_id,
            operation_origin=executor.operation_origin,
            request=source.request,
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
            settings=resolve_context(lineage).settings,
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
            await driver.open_context(context_id)
        prepared = None
        effects = RunningEffects()
        try:
            registration = next(item for item in driver.ops() if item.name == operation)
            if registration.prepare is None:
                raise ValueError("Registered Web request has no preparation")
            # A download retains its directory while the calling CodeRun lives.
            with sources.held_for(context.claim.code_run_id):
                prepared = await registration.prepare(arguments, ctx)
                peer = WebRequestExecution(
                    context,
                    ctx,
                    driver,
                    prepared,
                    tool_name=operation,
                    arguments=arguments,
                    effects=effects,
                )
                if grant_prepared:
                    await peer.grant(*prepared.requirements)
                if requirements:
                    await peer.grant(*requirements)
                yield peer
        finally:
            try:
                await effects.release_context(context_id)
                if prepared is not None:
                    prepared.close()
            finally:
                await driver.shutdown()
                await context.held.close()
                state.cleanup()
