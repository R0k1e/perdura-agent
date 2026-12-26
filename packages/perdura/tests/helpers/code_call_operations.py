"""The Host operations of one recorded call of code, on a stored Context.

The executor is the product's own; its Context ports are one real store. Every
collaborator a test does not state fails on first use.
"""

from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

import anyio
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
    RunOperation,
)
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import Message
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginBinding,
    PluginInstanceKey,
)
from perdura.abi.plugin.permission import PUBLIC_PERMISSION_DISCLOSURE
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithResult,
    HandleOperationSubmission,
    ShellInvocationIdentity,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus
from perdura.infra.persistence.message_log.context_row_reads import read_context_rows
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.execution.run_owned_operations import RunOwnedOperations
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.rows import OPERATION, context_record
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.actor_deadline import actor_test_deadline
from helpers.builtin_plugins import (
    builtin_plugin_package_snapshot,
    builtin_registry,
    load_builtin_plugin,
)
from helpers.context_store import SOURCE
from helpers.held_code_call import NoExternalInteraction, NoIMSessions
from helpers.lived_context import LivedContext, open_lived_context
from helpers.permission_call import CallLineage
from helpers.recorded_call_operations import recorded_call_operations
from helpers.requester_approval import UnexpectedRequesterApprovalTargets
from helpers.shell_runtime import default_shell_runtime_services
from helpers.stored_context import StoredContext


class _NoAdvance:
    """Nothing else writes here, so a wait ends only when its own code does."""

    async def receive(self) -> LogPosition:
        await anyio.sleep_forever()
        raise AssertionError("A wait without an advance cannot resume")

    async def aclose(self) -> None:
        pass


class CodeCallContext:
    """One Context whose code is running, and the ports its calls act through."""

    def __init__(
        self,
        root: Path,
        held: LivedContext,
        inference: InferenceAdmission,
        claim: CodeRunClaim,
    ) -> None:
        self.root, self.held = root, held
        self.inference, self.claim = inference, claim
        self.coordinator = ContextAdmissionCoordinator()
        self.commands: list[Command] = []
        self.receipts: list[AppendReceipt] = []
        self.sandbox = SandboxMode.WORKSPACE_WRITE
        self.approval = ApprovalPolicy.ON_REQUEST
        self.network = True
        self.before_commit: Callable[[Command], Awaitable[object]] | None = None
        self.backend = SecretOperationBackend(LocalSecretBackend(root / "secrets.json"))

    @property
    def context_id(self) -> ContextId:
        return self.held.store.context_id

    async def rows[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.held.store.read(question)

    async def committed(self) -> tuple[Message, ...]:
        """The facts the last Command of a call committed."""

        return tuple(
            [
                await self.held.message(self.context_id, message_id)
                for message_id in self.receipts[-1].message_ids
            ]
        )

    # The ports of the executor.

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        """The stored Context under the switches as the test last set them."""

        return await CallLineage(
            self.held, self.sandbox, self.approval, self.network
        ).lineage(context_id)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.held.read(context_id, question)

    async def now(self, asked: ContextId | ContextCaller) -> ContextNow:
        """The Context by its id, or the one of a caller that holds admission."""

        if isinstance(asked, ContextCaller):
            self.coordinator.require_held()
            return await self.held.now(asked.context_id)
        return await self.held.now(asked)

    def now_at_once(self, context_id: ContextId) -> ContextNow:
        assert context_id == self.context_id
        path = self.held.store.log.path
        return read_context_rows(path, context_id, context_now)

    def read_at_once[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        assert context_id == self.context_id
        return read_context_rows(self.held.store.log.path, context_id, question)

    async def read_command_receipt(self, *asked: object) -> object:
        return await self.held.read_command_receipt(*asked)

    async def get_message(self, *asked: object) -> object:
        return await self.held.get_message(*asked)

    async def preparation_state(self, caller) -> ContextNow:
        return await self.held.now(caller.context_id)

    async def submit(self, caller, command: Command) -> AppendReceipt:
        self.coordinator.require_held()
        if self.before_commit is not None:
            await self.before_commit(command)
        self.commands.append(command)
        receipt = await StoredContext.submit(self.held, caller.context_id, command)
        self.receipts.append(receipt)
        return receipt

    async def submit_held(
        self, context_id: ContextId, command: Command, **_deadline: object
    ) -> AppendReceipt:
        self.coordinator.require_held()
        return await StoredContext.submit(self.held, context_id, command)

    def subscribe(self, context_id: ContextId) -> "_NoAdvance":
        assert context_id == self.context_id
        return _NoAdvance()

    async def records_call(
        self,
        name: str,
        arguments: JsonObject | None = None,
        *,
        phase: OperationPhase = OperationPhase.REQUEST_COMMITTED,
        claim: CodeRunClaim | None = None,
    ) -> NativeOperationRecord:
        return await self.held.calls(
            claim or self.claim, name, arguments or {}, phase=phase
        )

    def executor(
        self,
        call: NativeOperationRecord,
        *,
        services: Mapping[str, object] | None = None,
        secret_parameters: tuple[str, ...] = (),
    ) -> RunOwnedOperations:
        return recorded_call_operations(
            {
                "live_permissions": ContextLivePermissions(self.context_id, self),
                **(services or {}),
            },
            contexts=self,
            access=self,
            commands=self,
            coordinator=self.coordinator,
            context_id=self.context_id,
            operation_id=call.operation_id,
            operation_origin=call.origin,
            instance_root=self.root,
            clock=lambda: OccurredAt(self.held.time),
            deadline_factory=actor_test_deadline,
            user_timezone="UTC",
            secret_backend=self.backend,
            secret_parameters=secret_parameters,
        )


async def open_code_call_context(
    root: Path,
) -> CodeCallContext:
    """A Context in which the person asked and the Agent's code started."""

    held = await open_lived_context(root / "domain.db")
    inference = await held.answers(await held.hears("Do it"))
    claim = await held.runs("code", inference)
    return CodeCallContext(root, held, inference, claim)


class _NoWorkspaceMessages:
    """No workspace exists beside this Context to restore or deliver to."""

    def workspace_sender(self, caller: ContextCaller) -> None:
        del caller

    async def send_channel(self, caller: ContextCaller, intent, **sent) -> None:
        del caller, intent, sent


def communication_services(context: CodeCallContext) -> dict[str, object]:
    """The collaborators a call that talks in the Context's own Channels reaches."""

    return {
        "context_messages": _NoWorkspaceMessages(),
        "filesystem_projection": ContextFilesystemProjection(
            context_id=context.context_id,
            run_id=None,
            workdir=context.root,
            workspace_access=FileAccess.READ_WRITE,
            shared_root=context.root / "shared",
            user_root=context.root,
            workspace_namespace=FilesystemNamespace.HOST,
            user_namespace=FilesystemNamespace.HOST,
        ),
        "im_admission": NoIMSessions(),
        "interaction_support": NoExternalInteraction(),
        "requester_targets": UnexpectedRequesterApprovalTargets(),
        "endpoint_limit": 8,
        "deliveries_per_minute": 60,
        "public_base_url": "",
    }


class CodeCallProviderContext:
    """What a Channel or provider effect reads of the call that runs it."""

    instance_id = LOCAL_INSTANCE_ID

    workdir = None

    def __init__(
        self,
        executor: RunOwnedOperations,
        request: SyscallRequest | None = None,
    ) -> None:
        self.run_owned_operations, self.request = executor, request

    @property
    def context_id(self) -> ContextId:
        return self.run_owned_operations.call.context_id

    pending_signals = frozenset()
    settings = ExecutionSettings()

    @property
    def deadline(self) -> object:
        return self.run_owned_operations.call.deadline_factory()

    @property
    def context_lineage(self) -> tuple[ContextId, ...]:
        return (self.context_id,)

    @property
    def operation_id(self) -> OperationId:
        return self.run_owned_operations.call.operation_id

    @property
    def im_operations(self) -> object:
        return self.run_owned_operations.conversations.im_admission

    @property
    def live_permissions(self) -> object:
        return self.run_owned_operations.call.live_permissions

    async def require_permissions(self, requirements: object, **asked: object) -> None:
        asked.setdefault("reason", "Permission required for this effect")
        asked.pop("display", None)
        await self.run_owned_operations.require_permissions(requirements, **asked)


async def call_channel(
    context: CodeCallContext, operation: str, arguments: JsonObject
) -> object:
    """Running code makes one Channel call, prepared and run as the Host does."""

    call = await context.records_call(
        operation, arguments, phase=OperationPhase.EXECUTING
    )
    executor = context.executor(call, services=communication_services(context))
    ctx = CodeCallProviderContext(executor)
    prepared = await executor.prepare_host_operation(
        ChannelOperation(operation), arguments, ctx
    )
    try:
        await ctx.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(ctx)
    finally:
        prepared.close()


async def open_code_call_context_in_mode(
    root: Path, mode: RunInteractionMode
) -> CodeCallContext:
    """A Context set to this interaction mode, whose code then started."""

    held = await open_lived_context(root / "domain.db")
    record = await held.store.read(context_record)
    await held.happens(
        CHANGE_CONTEXT_SETTINGS,
        ChangeContextSettings(
            context_id=held.store.context_id,
            expected_revision=record.revision,
            settings=ExecutionSettings(interaction_mode=mode),
            message_id=MessageId("interaction-mode"),
            occurred_at=OccurredAt(held.time),
            source=SOURCE,
        ),
    )
    inference = await held.answers(await held.hears("Do it"))
    claim = await held.runs("code", inference)
    return CodeCallContext(root, held, inference, claim)


async def open_unattended_code_call_context(root: Path) -> CodeCallContext:
    """A Context set to ask nobody, whose code then started."""

    return await open_code_call_context_in_mode(
        root, RunInteractionMode.NON_INTERACTIVE
    )


async def run_interaction(
    executor: RunOwnedOperations, operation: object, arguments: JsonObject
) -> object:
    """Prepare one interaction of code and run it as the Host does."""

    ctx = CodeCallProviderContext(executor)
    prepared = await executor.prepare_host_operation(
        InteractionOperation(operation), arguments, ctx
    )
    try:
        await ctx.require_permissions(
            prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
        )
        return await prepared.invoke(ctx)
    finally:
        prepared.close()


async def read_operation(
    executor: RunOwnedOperations,
    operation: OperationOperation | RunOperation,
    arguments: JsonObject,
) -> object:
    """Read a stored record for a call of code, as the Host answers it."""

    ctx = CodeCallPorts(executor)
    prepared = await executor.prepare_host_operation(operation, arguments, ctx)
    return await prepared.invoke(ctx)


async def records_shell_handle(
    context: CodeCallContext,
    operation_id: str,
    *,
    result: JsonValue = None,
    producer: str = "shell.spawn",
) -> tuple[RunOwnedOperations, NativeOperationRecord, ShellInvocationIdentity]:
    """A call of code starts a shell command whose Handle may outlast it."""

    identity = ShellInvocationIdentity(
        invocation_id=operation_id, session_id="result-session", command=("true",)
    )
    call = await context.records_call(
        producer,
        {"session_id": identity.session_id, "command": list(identity.command)},
        phase=OperationPhase.EXECUTING,
    )
    source = context.executor(call)
    await source.submit_handle_operation(
        HandleOperationSubmission(
            operation_id=OperationId(operation_id),
            identity=identity,
            operation="shell.invocation",
            timeout_seconds=None,
        )
    )
    if result is not None:
        await source.complete_handle_operation(
            HandleCompletionWithResult(
                operation_id=OperationId(operation_id),
                identity=identity,
                operation="shell.invocation",
                status=OperationOutcome.SUCCEEDED,
                result=SyscallResult(value=result),
            )
        )
    record = await context.held.call(OperationId(operation_id))
    return source, record, identity


class _InstalledView:
    """The builtin declarations one admitted configuration runs."""

    def __init__(
        self,
        registry: PluginRegistry,
        drivers: RuntimeDriverRegistry,
        dispatcher: VFSDispatcher,
    ) -> None:
        self.registry = registry
        self.driver_registry = drivers
        self.dispatcher = dispatcher

    @property
    def resource_authority_index(self) -> object:
        raise AssertionError("Operation reads do not resolve Resources")

    def package(self, binding: PluginBinding) -> PluginModulePackage:
        package = self.registry.plugin_package(binding.name, binding.version)
        if package is None or package.content_digest != binding.content_digest:
            raise PermissionError("Runtime package differs from its admitted binding")
        return package.module


class _Installed:
    def __init__(self, view: _InstalledView) -> None:
        self.view = view

    def runtime_for(self, configuration: object) -> _InstalledView:
        del configuration
        return self.view

    def materialized_runtime(self, configuration: object) -> _InstalledView:
        del configuration
        return self.view

    async def ensure(self, configuration: object) -> None:
        del configuration

    async def release_views(self, context_id: ContextId) -> None:
        await self.view.driver_registry.release_context(context_id)


def installed_runtime(
    context: CodeCallContext,
    *,
    registry: PluginRegistry | None = None,
    drivers: RuntimeDriverRegistry | None = None,
    dispatcher: VFSDispatcher | None = None,
    security: Callable[[], HostSecurity] | None = None,
) -> ContextRuntimeQueries:
    """The configuration a call reads, over real builtin declarations."""

    dispatcher = dispatcher or VFSDispatcher()
    view = _InstalledView(
        registry or builtin_registry(),
        drivers or RuntimeDriverRegistry(dispatcher, browser_driver=None),
        dispatcher,
    )
    return ContextRuntimeQueries(
        context,
        coordinator=context.coordinator,
        defaults=ExecutionSettings(),
        materializer=_Installed(view),
        **({} if security is None else {"security": security}),
    )


def loaded_code_operations(code: CodeCallContext):
    """The builtin primitives and shell as loaded for this Context.

    Returns the dispatcher that serves a call of its code, the registered kernel
    operations by name, and the configuration queries the executor reads.
    """

    context_id = code.context_id
    dispatcher = VFSDispatcher()
    registry = PluginRegistry()
    drivers = RuntimeDriverRegistry(dispatcher, browser_driver=None)
    context = PluginContext(
        plugin_name="runtime",
        instance_key=PluginInstanceKey(
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=str(context_id),
            name="primitives",
            plugin_version=str(
                next(
                    item.manifest.version
                    for item in builtin_plugin_package_snapshot()
                    if item.manifest.name == "primitives"
                )
            ),
        ),
        registry=registry,
        driver_registry=drivers,
        egress=host_configured_egress,
        shell_runtime=default_shell_runtime_services(),
    )
    status = load_builtin_plugin(context, "primitives")
    assert status.status is PluginLoadStatus.LOADED, status.error
    shell_package = next(
        item
        for item in builtin_plugin_package_snapshot()
        if item.manifest.name == "tool-shell"
    )
    shell_context = PluginContext(
        plugin_name="runtime",
        instance_key=PluginInstanceKey(
            owner_kind=OwnerScopeKind.CONTEXT,
            owner_id=str(context_id),
            name="tool-shell",
            plugin_version=str(shell_package.manifest.version),
        ),
        registry=registry,
        driver_registry=drivers,
        egress=host_configured_egress,
        shell_runtime=default_shell_runtime_services(),
    )
    shell_status = load_builtin_plugin(shell_context, "tool-shell")
    assert shell_status.status is PluginLoadStatus.LOADED, shell_status.error
    configurations = installed_runtime(
        code, registry=registry, drivers=drivers, dispatcher=dispatcher
    )
    registrar = drivers.require_execution_registrar(
        RunOperation.CANONICAL_CODE.value,
        scope=(OwnerScopeKind.CONTEXT, str(context_id)),
    )
    registrations = tuple(registrar.ops())
    return dispatcher, {item.name: item for item in registrations}, configurations


class CodeCallPorts:
    """What a Plugin operation is handed for one recorded call of code."""

    run_id = None
    step_id = None
    pending_signals = frozenset()
    instance_id = LOCAL_INSTANCE_ID
    settings = ExecutionSettings(user_timezone="UTC")

    def __init__(self, executor: RunOwnedOperations) -> None:
        self.run_owned_operations = executor
        self.context_id = executor.call.context_id
        self.operation_id = executor.call.operation_id
        self.context_lineage = (executor.call.context_id,)
        self.workspace_context_id = executor.call.context_id

    @property
    def deadline(self) -> LocalDeadline:
        return self.run_owned_operations.call.deadline_factory()

    @property
    def request(self) -> SyscallRequest:
        identity = str(self.operation_id)
        return self.run_owned_operations.call.read_at_once(
            lambda rows: rows.get(OPERATION, identity)
        ).request

    @property
    def live_permissions(self) -> object:
        return self.run_owned_operations.call.live_permissions

    async def require_permissions(
        self,
        requirements,
        *,
        reason: str = "Permission required for this effect",
        ownership=(),
        disclosure=PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases=(),
        display=None,
    ) -> None:
        del display
        await self.run_owned_operations.require_permissions(
            requirements,
            reason=reason,
            ownership=ownership,
            disclosure=disclosure,
            refusal_aliases=refusal_aliases,
        )
