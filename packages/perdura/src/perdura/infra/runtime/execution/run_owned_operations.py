"""Everything a provider may ask for one recorded call of code."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.event_operations import EventRequest
from perdura.abi.execution.handle_work import HandleWork
from perdura.abi.execution.plugin_operations import PluginRequest
from perdura.abi.execution.python_value import (
    PythonValueRef,
)
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    InteractionOperation,
    OperationOperation,
    PluginOperation,
    RunOperation,
    SkillOperation,
    WorkOperation,
)
from perdura.abi.execution.syscall import (
    OperationRecord,
)
from perdura.abi.execution.verified_route import (
    GrantedObject,
)
from perdura.abi.execution.work_operations import (
    WorkCancelRequest,
    WorkRequest,
)
from perdura.abi.json import (
    JsonObject,
    JsonValue,
)
from perdura.abi.plugin.channel import (
    ChannelOperation,
)
from perdura.abi.plugin.email import EmailOutboundIntent, EmailOutboundQueuedReceipt
from perdura.abi.plugin.file_shown import FileShowDetection
from perdura.abi.plugin.host_ports import (
    PluginKernelOpRegistrar,
    PluginKernelOpRuntimeOwner,
    PreparedEffectPort,
)
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
    contribution_owner_chain,
)
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    MessagingAccountPermissionObject,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
)
from perdura.abi.plugin.secret_materialization import (
    SecretMaterializationRequest,
)
from perdura.abi.plugin.security import (
    SecretBindingMetadata,
    SecretResolverPort,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleOperationSubmission,
)
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.prepared_communication_targets import (
    context_secret_revisions,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.infra.runtime.execution.call_conversations import CallConversations
from perdura.infra.runtime.execution.call_files import CallFiles
from perdura.infra.runtime.execution.call_secrets import CallSecrets
from perdura.infra.runtime.execution.handle_records import HandleRecords
from perdura.infra.runtime.execution.host_operations import HostOperations
from perdura.infra.runtime.execution.im_setup_calls import IMSetupCalls
from perdura.infra.runtime.execution.operation_reads import OperationReads
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.infra.runtime.execution.run_communication_operations import (
    RunCommunicationOperations,
)
from perdura.infra.runtime.execution.run_event_operations import EventServices
from perdura.infra.runtime.execution.search_selection import SearchSelection
from perdura.infra.runtime.execution.v0_1_4_port_compat import ReleasedPortMethods
from perdura.infra.runtime.execution.web_transfers import WebTransfers
from perdura.kernel.syscall.commands import RecordSyscallRequest
from perdura.primitive.identities import (
    OperationId,
    SecretRevision,
)


@dataclass(frozen=True)
class RunOwnedOperations(ReleasedPortMethods):
    """The operations of one call: its own authority and the parts that use it."""

    call: RecordedCall
    conversations: CallConversations
    files: CallFiles
    secrets: CallSecrets
    handles: HandleRecords
    host: HostOperations
    search: SearchSelection
    transfers: WebTransfers
    im_setup: IMSetupCalls

    @property
    def messaging(self) -> RunCommunicationOperations:
        return self.conversations.communication(self.call)

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
    ) -> GrantedObject:
        return await self.call.require_permissions(
            requirements,
            reason=reason,
            ownership=ownership,
            disclosure=disclosure,
            refusal_aliases=refusal_aliases,
            display=display,
        )

    async def require_callable_availability(
        self, name: str, *, provider_owner: str
    ) -> None:
        await self.call.require_callable_availability(
            name, provider_owner=provider_owner
        )

    def permission_revision(self) -> object:
        return self.call.permission_revision()

    async def python_value_fingerprint(self, reference: PythonValueRef) -> str:
        return await self.call.python_value_fingerprint(reference)

    def code_author(self) -> str:
        return self.call.code_author()

    def tool_call_operations(self, invocation_key: str) -> tuple[OperationRecord, ...]:
        return self.call.tool_call_operations(invocation_key)

    async def read_messaging_secret_bindings(
        self, account: MessagingAccountPermissionObject
    ) -> dict[str, SecretBindingMetadata]:
        return await self.secrets.messaging_bindings(account)

    async def materialize_secrets(
        self, request: SecretMaterializationRequest
    ) -> SecretResolverPort:
        return await self.secrets.materialize(request)

    async def resolve_secret_inputs(
        self, tool_name: str, arguments: JsonObject
    ) -> ResolvedSecretArguments | None:
        return await self.secrets.resolve_inputs(tool_name, arguments)

    async def prepare_operation(
        self,
        operation: OperationOperation | RunOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        return await OperationReads(self.call).prepare(operation, arguments, ctx)

    async def prepare_work(
        self, operation: WorkOperation, request: WorkRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self.host.prepare_work(operation, request, ctx)

    async def prepare_event(
        self, operation: EventOperation, request: EventRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self.host.prepare_event(operation, request, ctx)

    async def prepare_interaction(
        self,
        operation: InteractionOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        return await self.host.prepare_interaction(operation, arguments, ctx)

    async def prepare_channel(
        self,
        operation: ChannelOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        return await self.host.prepare_channel(operation, arguments, ctx)

    async def prepare_plugin(
        self, operation: PluginOperation, request: PluginRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self.host.prepare_plugin(operation, request, ctx)

    async def skill(
        self, operation: SkillOperation, arguments: JsonObject
    ) -> JsonValue:
        return await self.host.skill(operation, arguments)

    async def stage_attachments(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment, ...]:
        return await self.files.stage_attachments(files)

    async def publish_file_shown(self, fact: FileShowDetection, content: bytes) -> None:
        await self.files.publish_file_shown(fact, content)

    async def publish_observation_shown(self, fact: ObservationShownFact) -> None:
        await self.files.publish_observation_shown(fact)

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        return await self.messaging.submit_outbound_email(intent)

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        await self.handles.submit(submission)

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        await self.handles.complete(completion)

    async def complete_context_handle_operation(
        self, completion: HandleCompletion
    ) -> None:
        await self.handles.complete_earlier(completion)

    async def cancel_handle_work(self, operation_id: OperationId) -> bool:
        return await self.handles.cancel(operation_id)

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        return self.handles.record(operation_id)

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        return self.handles.records()

    def context_secret_revisions(self) -> Mapping[str, SecretRevision]:
        return context_secret_revisions(
            self.call.contexts.now_at_once(self.call.context_id)
        )

    def acquired_execution_registrars(
        self, operation_name: str
    ) -> tuple[PluginKernelOpRegistrar, ...]:
        """Every registrar this Context's materialized views already acquired.

        A CodeRun's call reads the configuration current when it is made, so
        an effect an earlier call started may be owned by an earlier view. The
        Context's lineage selects the same nearest owner in each view. This
        read does not construct a provider.
        """

        configurations = self.call.configurations
        chain = contribution_owner_chain(
            context_lineage=tuple(
                revision.context_id
                for revision in configurations.resident_configuration(
                    self.call.context_id
                ).lineage
            )
        )
        acquired: list[PluginKernelOpRegistrar] = []
        for view in configurations.materialized_runtimes(self.call.context_id):
            registrar = _acquired_execution_registrar(
                view.driver_registry, operation_name, chain
            )
            if registrar is not None and all(
                registrar is not seen for seen in acquired
            ):
                acquired.append(registrar)
        return tuple(acquired)


def run_owned_operations(
    call: RecordedCall,
    conversations: CallConversations,
    files: CallFiles,
    *,
    events: EventServices,
    plugin_agent: PluginAgentUseCasesPort,
    secret_backend: SecretOperationPort,
    cancel_delegated: Callable[[WorkCancelRequest, OperationId], Awaitable[JsonObject]],
    cancel_handle_work: Callable[[OperationId], Awaitable[bool]],
    run_beside: Callable[[RecordSyscallRequest, HandleWork], Awaitable[None]],
) -> RunOwnedOperations:
    """The complete operations of a call, every part on the same call."""

    secrets = CallSecrets(call, events.instance_state, secret_backend)
    return RunOwnedOperations(
        call=call,
        conversations=conversations,
        files=files,
        secrets=secrets,
        handles=HandleRecords(call, cancel_handle_work),
        host=HostOperations(
            call,
            files,
            conversations,
            secrets,
            events,
            plugin_agent,
            cancel_delegated,
        ),
        search=SearchSelection(call, secrets, events.instance_state),
        transfers=WebTransfers(call, conversations.filesystem, events.instance_state),
        im_setup=IMSetupCalls(call, run_beside),
    )


@runtime_checkable
class _ChainExecutionIndex(Protocol):
    def resolve_execution_registrar(
        self, operation_name: str, *, chain: ContributionOwnerChain
    ) -> PluginKernelOpRegistrar | None: ...


def _acquired_execution_registrar(
    registry: object, operation_name: str, chain: ContributionOwnerChain
) -> PluginKernelOpRegistrar | None:
    """The registrar this chain already acquired, never a cold construction."""

    if not isinstance(registry, _ChainExecutionIndex):
        return None
    registrar = registry.resolve_execution_registrar(operation_name, chain=chain)
    if isinstance(registrar, PluginKernelOpRuntimeOwner):
        return registrar.acquired_registrar
    return registrar
