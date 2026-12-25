"""Admitted Run operations over the canonical owning Context writer."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from math import isfinite
from pathlib import Path
from typing import Protocol, TypeVar, runtime_checkable
from urllib.parse import urlsplit

import anyio
from anyio import to_thread
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    ContextCaller,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.effect_admission import (
    EffectClaim,
    PreparedEffectAdmission,
)
from perdura.abi.execution.event_operations import EventRequest
from perdura.abi.execution.native_admission import NativeOperationAdmission
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.plugin_operations import PluginRequest
from perdura.abi.execution.python_value import (
    PythonValueRef,
)
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    IMSetupLifecycleSubmission,
    InteractionOperation,
    OperationOperation,
    PluginOperation,
    RunOperation,
    SkillOperation,
    WorkOperation,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.execution.search_admission import (
    WEB_SEARCH_START,
    ConfiguredSearchAdmission,
    ModelSearchAdmission,
    SearchAdmission,
    SearchImplementationPin,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorizationState,
    OperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.syscall_wait import bound_code_end
from perdura.abi.execution.verified_route import (
    AdmissionLease,
    GrantedObject,
)
from perdura.abi.execution.web_transfer_admission import (
    WebTransferAdmission,
    WebTransferGrant,
    WebTransferKind,
    WebTransferOperationPort,
)
from perdura.abi.execution.work_operations import (
    WorkCancelRequest,
    WorkCreateRequest,
    WorkRequest,
)
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    validate_json_object_projection,
    validate_json_value,
)
from perdura.abi.plugin.channel import (
    ChannelOperation,
    ChannelSendIntent,
    IMSessionBinding,
    InteractionRequestLifecycleState,
    SentMessageDelivery,
)
from perdura.abi.plugin.configuration import PluginConfigInheritanceUnit
from perdura.abi.plugin.email import EmailOutboundIntent, EmailOutboundQueuedReceipt
from perdura.abi.plugin.file_shown import FileShowDetection, FileShownFact
from perdura.abi.plugin.gateway import IMDiscoveredSession
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.host_ports import (
    PluginKernelOpRegistrar,
    PluginKernelOpRuntimeOwner,
    PreparedEffect,
    PreparedEffectPort,
)
from perdura.abi.plugin.im_setup_permission import im_setup_permission
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.plugin.messaging_identity import read_im_profiles, resolve_im_account
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.observation_shown import ObservationShownFact
from perdura.abi.plugin.ownership import (
    ContributionOwnerChain,
    IMProfileOwner,
    OwnerScopeKind,
    PluginInstanceKey,
    contribution_owner_chain,
)
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    ContextPermissionObject,
    FilesystemRefusalAliases,
    LivePermissionResolver,
    MessagingAccountPermissionObject,
    NetworkNamespace,
    PermissionDeniedError,
    PermissionDisclosure,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
    RequestDisplay,
    RuntimeResourcePermissionObject,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider import ProviderCapability, ProviderCredentialMode
from perdura.abi.plugin.provider_search import (
    PreparedProviderSearchPort,
    PreparedProviderSearchRoute,
    ProviderSearchError,
    ProviderSearchRequest,
    ProviderSearchRow,
    WebSearchProvider,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.secret_binding_permission import (
    owned_secret_requirements,
    secret_binding_object,
)
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    declared_secret_leaves,
    fill_secret_leaves,
    leaves_secret_names,
)
from perdura.abi.plugin.secret_materialization import (
    MaterializedSecretBindings,
    SecretMaterializationRequest,
)
from perdura.abi.plugin.security import (
    NamedSecretBindings,
    SecretBindingMetadata,
    SecretMaskedError,
    SecretNotBoundError,
    SecretResolverPort,
    referenced_secret_names,
    secret_mask,
)
from perdura.abi.plugin.selected_model import (
    SelectedProviderModelMetadata,
    selected_model_service_object,
)
from perdura.abi.plugin.web_search_configuration import PreparedWebSearchService
from perdura.abi.resource_attachment import ResourceAttachment, SubmittedResource
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleOperationSubmission,
    HandlePublicIdentity,
    IMActivationDelivery,
    WebDownloadIdentity,
    WebRequestIdentity,
    WebSearchIdentity,
)
from perdura.abi.tool.specification import HandleSpec
from perdura.app.authorization_review import complete_recorded_ancestor_reviews
from perdura.app.configured_search_service import select_configured_search_service
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextLogAdvanceSubscription,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_messages import ContextChannelSender
from perdura.app.context_execution_port import ContextExecutionReceipts
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.prepared_communication_targets import (
    RequesterApprovalTargets,
    StepChannelTargetAuthority,
    channel_owner_context,
    channel_target_requirements,
    context_secret_revisions,
)
from perdura.app.reclaimed_workspace_reopening import deliver_to_workspace
from perdura.app.secret_materialization import (
    SelectedServiceCredentials,
    current_secret_binding,
    materialize_current_secrets,
    materialized_secret_resolver,
    select_messaging_binding_configuration,
    select_messaging_secret_bindings,
    select_secret_materialization,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.work_result_files import SubmissionFile
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.context_execution_access import require_recorded_call
from perdura.infra.runtime.egress_grant import grant_egress
from perdura.infra.runtime.execution.long_text_spill import resolve_json_value
from perdura.infra.runtime.execution.pre_effect_authorization import (
    AuthorizationVerdict,
    approval_verdict,
    authorization_note_target,
    note_authorization,
)
from perdura.infra.runtime.execution.run_communication_operations import (
    PreparedCrossContextChannelSend,
    RunCommunicationOperations,
    RunIMAdmission,
)
from perdura.infra.runtime.execution.run_event_operations import (
    ContextWebhookSecrets,
    RunEventOperations,
    RunWebhookOperations,
)
from perdura.infra.runtime.execution.run_interaction_operations import (
    InteractionSupportPort,
    PreparedInteractionQuery,
    RunInteractionOperations,
    requested_requirements,
)
from perdura.infra.runtime.execution.run_work_operations import RunWorkOperations
from perdura.infra.runtime.execution.web_transfer_operation import (
    WebTransferOperation,
    web_transfer_requirements,
)
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.infra.runtime.object_grant import (
    grant_with_approval,
    unwrap_grant,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.held_reply import (
    answers_a_person,
    require_held_user_reply,
)
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.communication.stored_messages import StoredMessageReads
from perdura.kernel.context.code_run_definitions import CodeRunSubmitted
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.history_not_loaded import messages_not_loaded
from perdura.kernel.context.operation_source import (
    caller_endpoint,
    calling_code,
    operation_source,
    validate_live_operation_permission_origin,
)
from perdura.kernel.context.permissions import (
    resolve_context_permissions,
)
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    ResolvedContext,
)
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.unread_configuration import UnreadRunConfiguration
from perdura.kernel.context.work.publications import PublicationFile
from perdura.kernel.execution.file_shown_messages import (
    SHOW_FILE_SHOWN,
    PublishFileShown,
)
from perdura.kernel.execution.namespace_state import StepRuntimeMailboxHandleBinding
from perdura.kernel.execution.observation_shown_messages import (
    SHOW_OBSERVATION,
    PublishObservationShown,
)
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.handle_state import operation_handle_state
from perdura.kernel.operation.handle_terminal_command import (
    handle_completion_command,
    handle_public_identity,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    NativeOperationState,
    project_operation_result,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_AUTHORIZATION,
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_TIMED_OUT,
    RecordSyscallCancelled,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallRequest,
    RecordSyscallTimedOut,
    handle_command_id,
    handle_started_command,
    record_handle_request,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
    SecretRevision,
    StepId,
)
from perdura.primitive.text_redaction import secret_argument_replacements
from pydantic import BaseModel, ConfigDict, TypeAdapter
from returns.result import Failure

_HANDLE_PUBLIC_IDENTITY = TypeAdapter(HandlePublicIdentity)


_Granted = TypeVar("_Granted")


class WebSearchNotConfigured(Exception):
    """web.search has no usable search service: a setup fact, not a permission.

    Expected: the Agent is told what is missing and to tell the user, because
    no approval or retry can supply it.
    """

    def __init__(self, missing: str) -> None:
        self.missing = missing
        super().__init__(missing)

    @property
    def agent_sentence(self) -> str:
        return (
            f"web.search is not set up: {self.missing}. This is a configuration "
            "problem, not a permission: the user can configure "
            "a search service or a model with search."
        )


def _live_calls(state: ContextState) -> NativeOperationState:
    """The Operations that hold a live call: a current view holds each unsettled one.

    The resident state is a current view once its history goes unused, while
    a call of code may still run.
    """

    if isinstance(state, CurrentContextState):
        return state.current_operations
    return state.operations


@runtime_checkable
class StoredMessageStore(Protocol):
    """Paged reads of one Context's stored Messages below one order."""

    async def stored_messages(
        self, context_id: ContextId, *, through: int
    ) -> StoredMessageReads: ...


class RunOperationContexts(ContextExecutionReceipts, Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    async def current(self, context_id: ContextId) -> ContextState:
        """Current state, without loading history the owner has not loaded."""
        ...

    def resident_state(self, context_id: ContextId) -> ContextState: ...
    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


class RunOperationAdmission(Protocol):
    async def snapshot(self, caller: ContextCaller) -> ContextState: ...
    async def preparation_state(self, caller: ContextCaller) -> ContextState: ...
    async def submit(
        self, caller: ContextCaller, command: Command
    ) -> AppendReceipt: ...


class RunOperationCommands(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class ResourceRegistrarPort(Protocol):
    async def register(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: MediaType,
        occurred_at: OccurredAt,
    ) -> ResourceId: ...
    def materialize_path(self, resource_id: ResourceId) -> str: ...


class SubmissionFileReader(Protocol):
    async def read_held(self, caller: ContextCaller, path: str) -> SubmissionFile: ...


class CallSources(Protocol):
    """The source versions one call rests on."""

    @property
    def versions(self) -> tuple[SourceRead, ...]: ...

    async def confirm_pages(self) -> None:
        """Ask the pages again when the call waited for an approval."""
        ...

    async def confirm_held(self) -> None:
        """Compare files and Runtime revisions; the caller holds the Context."""
        ...


@dataclass(frozen=True)
class RunOperationServices:
    requester_targets: RequesterApprovalTargets
    context_messages: ContextChannelSender
    filesystem_projection: ContextFilesystemProjection
    plugin_agent: PluginAgentUseCasesPort
    resources: ResourceRegistrarPort
    submission_files: SubmissionFileReader | None
    file_sources: FileWatchAuthority
    interaction_support: InteractionSupportPort
    live_permissions: LivePermissionResolver
    im_admission: RunIMAdmission
    instance_state: Callable[[], InstanceState]
    settings: SettingsUseCases
    public_base_url: str
    endpoint_limit: int
    deliveries_per_minute: int
    sandbox_profile: SandboxProfile
    configurations: ContextRuntimeQueries | None = None
    cancel_delegated: (
        Callable[[WorkCancelRequest, OperationId], Awaitable[JsonObject]] | None
    ) = None


class _PreparedCanonicalCode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_operation_id: OperationId
    owner_context_id: ContextId
    owner_run_id: RunId
    step_id: StepId
    created_step_id: StepId | None = None


class _PreparedNativeCanonicalCode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_operation_id: OperationId
    owner_context_id: ContextId
    code_run_id: CodeRunId
    claim_id: MessageId
    submitted_message_id: MessageId
    created_step_id: StepId | None = None


class _PreparedOperationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_operation_id: OperationId
    operation: OperationOperation
    operation_id: OperationId
    owner_context_id: ContextId
    owner_run_id: RunId | None
    settle_seconds: float | None


@dataclass(frozen=True)
class _ProviderSearchSelection:
    model: SelectedProviderModelMetadata
    capability: ProviderCapability
    route: PreparedProviderSearchRoute
    target: ServicePermissionObject


@dataclass(frozen=True)
class _PreparedProviderSearch:
    target: ServicePermissionObject
    host_admission: ModelSearchAdmission
    _invoke: Callable[
        [OperationId, str, int, LocalDeadline | None],
        Awaitable[tuple[ProviderSearchRow, ...]],
    ] = field(repr=False)

    operation_id: OperationId | None = None

    def bind(self, operation_id: OperationId) -> PreparedProviderSearchPort:
        if self.operation_id is not None and self.operation_id != operation_id:
            raise ContextAccessDenied("Prepared search is already bound")
        return replace(self, operation_id=operation_id)

    async def invoke(
        self, query: str, num_results: int, deadline: LocalDeadline | None
    ) -> tuple[ProviderSearchRow, ...]:
        if self.operation_id is None:
            raise ContextAccessDenied("Provider search requires its native Handle")
        return await self._invoke(self.operation_id, query, num_results, deadline)


@dataclass(frozen=True)
class RunOwnedOperationExecutor(PreparedEffectAdmission):
    """The Host operations of one recorded call, bound to its origin.

    A call of a Step names its Run and Step. A call of a CodeRun names
    neither, so a method that reads ``run_id``, ``step_id`` or ``caller``
    refuses it until that method states what proves a CodeRun's call there.
    """

    contexts: RunOperationContexts
    access: RunOperationAdmission
    commands: RunOperationCommands
    coordinator: ContextAdmissionCoordinator
    context_id: ContextId
    origin_run_id: RunId | None
    origin_step_id: StepId | None
    operation_id: OperationId
    operation_origin: OperationOrigin
    instance_root: Path
    clock: Callable[[], OccurredAt]
    deadline_factory: Callable[[], LocalDeadline]
    user_timezone: str | None
    secret_backend: SecretOperationPort
    services: RunOperationServices
    mailbox_handle_bindings: tuple[StepRuntimeMailboxHandleBinding, ...] = ()
    sources: CallSources | None = None
    _posted_message_ids: list[MessageId] = field(default_factory=list, init=False)
    _committed: list[CommandId] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        from_code = isinstance(self.operation_origin, CodeRunOperationOrigin)
        if from_code is not (self.origin_run_id is None) or from_code is not (
            self.origin_step_id is None
        ):
            raise ValueError("An operation origin names its Run and Step, or neither")

    def for_operation(self, operation_id: str) -> "RunOwnedOperationExecutor":
        """These operations, acting for the ongoing Operation this call started."""

        return replace(self, operation_id=OperationId(operation_id))

    @property
    def run_id(self) -> RunId:
        if self.origin_run_id is None:
            raise ContextAccessDenied("This operation requires an originating Run")
        return self.origin_run_id

    @property
    def step_id(self) -> StepId:
        if self.origin_step_id is None:
            raise ContextAccessDenied("This operation requires an originating Step")
        return self.origin_step_id

    @property
    def code_claim_id(self) -> MessageId | None:
        origin = self.operation_origin
        return (
            origin.claim_message_id
            if isinstance(origin, CodeRunOperationOrigin)
            else None
        )

    @property
    def source_versions(self) -> tuple[SourceRead, ...]:
        return () if self.sources is None else self.sources.versions

    def _goal_epoch(self, state: ContextState) -> int:
        """The goal this call was admitted under."""

        if self.origin_run_id is not None:
            return run_by_id(state, self.origin_run_id).permission_goal_epoch
        authorization = self._source(state).authorization
        return (
            state.record.permission_goal_epoch
            if authorization is None
            else authorization.goal_epoch
        )

    async def _configuration_held(self, state: ContextState) -> BuiltContext:
        """A Run keeps the configuration it was admitted with; code reads the current one."""

        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("A CodeRun's call requires current configuration")
        if self.origin_run_id is not None:
            return await queries.prepare_configuration(
                await self._run_configuration(state, self.origin_run_id)
            )
        return await queries.configuration_for_held(state)

    async def _run_configuration(
        self, state: ContextState, run_id: RunId
    ) -> ResolvedContext:
        """The configuration a retired Run was admitted with."""

        run = run_by_id(state, run_id)
        queries = self.services.configurations
        if queries is None:
            return run.configuration
        return (await queries.run_with_configuration(run)).configuration

    async def _prepared_configuration(
        self, configurations: ContextRuntimeQueries
    ) -> BuiltContext:
        """What this call reads its registrations under, with its view built."""

        if self.origin_run_id is None:
            return await configurations.prepared_resident(self.context_id)
        configuration = run_by_id(self.snapshot(), self.origin_run_id).configuration
        return await configurations.prepare_configuration(configuration)

    @property
    def caller(self) -> ContextCaller:
        return ContextCaller(
            context_id=self.context_id,
            run_id=self.origin_run_id,
            operation_id=self.operation_id,
        )

    @property
    def committed_message_ids(self) -> tuple[MessageId, ...]:
        return tuple(dict.fromkeys(self._posted_message_ids))

    def snapshot(self) -> ContextState:
        state = self.contexts.resident_state(self.context_id)
        if state.record.context_id != self.context_id:
            raise ContextAccessDenied("Operation read returned another Context")
        return state

    async def stored_messages(self, state: ContextState) -> StoredMessageReads:
        """Paged reads of the Messages `state` knows, below its count."""

        if not isinstance(self.contexts, StoredMessageStore):
            raise messages_not_loaded()
        return await self.contexts.stored_messages(
            self.context_id, through=state.communication.message_count
        )

    def tool_call_operations(self, invocation_key: str) -> tuple[OperationRecord, ...]:
        state = self.snapshot()
        self._source(state)
        if isinstance(self.operation_origin, CodeRunOperationOrigin):
            return tuple(
                item
                for item in state.operations.of_code_run(
                    self.operation_origin.claim_message_id
                )
                if item.request.invocation_key == invocation_key
            )
        return state.operations.invoked_by(self.run_id, invocation_key)

    async def require_callable_availability(
        self, name: str, *, provider_owner: str
    ) -> None:
        if self.coordinator.held_by_current_task():
            await self._require_callable_availability_held(
                name, provider_owner=provider_owner
            )
            return
        async with self.coordinator.hold():
            await self._require_callable_availability_held(
                name, provider_owner=provider_owner
            )

    async def _require_callable_availability_held(
        self, name: str, *, provider_owner: str
    ) -> None:
        self.coordinator.require_held()
        state = await self._validate_source()
        source = self._source(state)
        if str(source.request.name) != name:
            raise ContextAccessDenied(
                "Structural admission requires the exact native operation"
            )
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError(
                "Structural admission requires the selected runtime registry"
            )
        configuration = await self._configuration_held(state)
        condition = queries.runtime_for(
            configuration
        ).registry.resolve_syscall_availability(name, provider_owner=provider_owner)
        # An internal native operation may have no public callable in this
        # provider. Its typed target preparation remains authoritative.
        if condition is None:
            return
        arguments = validate_json_object_projection(
            source.request.arguments,
            location="Registered native operation arguments",
        )
        if not condition.allows(
            configuration.layer,
            caller=self.context_id,
            arguments=arguments,
        ):
            raise ContextAccessDenied(
                "Registered operation is not available to this caller and target"
            )

    async def _admitted_preparation(self) -> ContextState:
        """Read this operation before or after the effect barrier.

        Matching the recorded request is preparation, not a provider command.
        Provider commands keep ``access.snapshot`` and still require
        ``EXECUTING``. Preparation uses its own typed admission port.
        """

        return await self.access.preparation_state(self.caller)

    async def validate(self, name: str, arguments: JsonObject) -> ContextState:
        self.coordinator.require_held()
        state = await self._admitted_preparation()
        operation = self._source(state)
        require_recorded_call(
            operation.request,
            SyscallName(name),
            arguments,
            secret_parameters=await self._secret_parameters(name),
            repository=FilesystemPythonValueRepository(
                context_store_root(self.instance_root, self.context_id)
            ),
        )
        return state

    def _source(self, state: ContextState) -> OperationRecord:
        operations = _live_calls(state)
        operation = operations.require(self.operation_id)
        if (
            operation.context_id != self.context_id
            or operation.run_id != self.origin_run_id
            or operation.origin != self.operation_origin
            or operations.origin_step_id(operation) != self.origin_step_id
        ):
            raise ContextAccessDenied("Operation does not match its admitted origin")
        return operation

    async def submit(self, command: Command) -> AppendReceipt:
        self.coordinator.require_held()
        if command.name not in {
            ADMIT_PERMISSION_APPROVAL,
            RECORD_SYSCALL_AUTHORIZATION,
        }:
            # Later commits belong to an effect that already began.
            if self.sources is not None and not self._committed:
                await self.sources.confirm_held()
            self._committed.append(command.command_id)
        receipt = await self.access.submit(self.caller, command)
        posted_id: MessageId | None = None
        if command.name == POST_MESSAGE:
            if not isinstance(command.data, PostCommunicationMessage):
                raise TypeError("Post Message command requires its canonical payload")
            posted_id = command.data.message_id
        elif command.name == ADMIT_PERMISSION_APPROVAL:
            if not isinstance(command.data, AdmitPermissionApproval):
                raise TypeError("Approval admission requires its canonical payload")
            # A card already pending for the same objects is reused, not posted.
            if command.data.post.message_id in receipt.message_ids:
                posted_id = command.data.post.message_id
        if posted_id is not None:
            if posted_id not in receipt.message_ids:
                raise RuntimeError("Post Message receipt omitted the committed message")
            self._posted_message_ids.append(posted_id)
        return receipt

    def command_id(self, operation: str) -> CommandId:
        return CommandId(f"syscall:{self.operation_id}:{operation}")

    async def _secret_parameters(self, name: str) -> tuple[str, ...]:
        configurations = self.services.configurations
        if configurations is None:
            return ()
        configuration = await self._prepared_configuration(configurations)
        return configurations.runtime_for(
            configuration
        ).registry.resolve_syscall_secret_parameters(name)

    async def secret_replacements(
        self,
        arguments: JsonObject,
    ) -> tuple[tuple[str, str], ...]:
        source = self._source(self.snapshot())
        return secret_argument_replacements(
            arguments,
            await self._secret_parameters(str(source.request.name)),
        )

    async def run(self, operation: RunOperation, arguments: JsonObject) -> JsonValue:
        async with self.coordinator.hold():
            state = await self.validate(operation.value, arguments)
            prepared = await self._prepare_canonical_code_held(state, arguments)
        return await self._read_canonical_code(prepared)

    def _context_read_requirement(self) -> PermissionRequirement:
        return PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
            ),
            level=PermissionLevel.READ,
        )

    async def _prepare_canonical_code_held(
        self, state: ContextState, arguments: JsonObject
    ) -> _PreparedCanonicalCode | _PreparedNativeCanonicalCode:
        self.coordinator.require_held()
        # Namespace observation retains this field for historical Step IDs
        # and the claim identity of a native CodeRun alike.
        identity = arguments.get("step_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("run.canonical_code requires a Step identity")
        created = arguments.get("created_step_id")
        if created is not None and (
            not isinstance(created, str) or not created.strip()
        ):
            raise ValueError("run.canonical_code requires a valid defining identity")
        created_step_id = None if created is None else StepId(created.strip())
        read = self._context_read_requirement()
        await self._require_permissions_held(
            (read,), ownership=(read,), reason="Read the actual Context code metadata"
        )
        claim_id = MessageId(identity.strip())
        record = state.code_runs.record_for_claim(claim_id)
        if record is not None:
            if state.record.context_id != self.context_id:
                raise ContextAccessDenied("Canonical source belongs to another Context")
            return _PreparedNativeCanonicalCode(
                call_operation_id=self.operation_id,
                owner_context_id=self.context_id,
                code_run_id=record.code_run_id,
                claim_id=claim_id,
                submitted_message_id=record.submitted_message_id,
                created_step_id=created_step_id,
            )
        step_id = StepId(identity.strip())
        # A carried function may name an earlier Run in this Context's lineage.
        step = legacy_steps.find_step(state, step_id)
        if step is None or step.context_id != self.context_id:
            raise ValueError("run.canonical_code: Step belongs to a different Context")
        if step.execution is None:
            raise ValueError("run.canonical_code: Step has no recorded execution")
        return _PreparedCanonicalCode(
            call_operation_id=self.operation_id,
            owner_context_id=step.context_id,
            owner_run_id=step.run_id,
            step_id=step.step_id,
            created_step_id=created_step_id,
        )

    def _canonical_source_reference(
        self, state: ContextState, identity: StepId
    ) -> JsonObject:
        """The defining execution's retained identity without reading its source."""
        record = state.code_runs.record_for_claim(MessageId(str(identity)))
        if record is not None:
            return {"code_run_id": str(record.code_run_id), "title": record.title}
        step = legacy_steps.find_step(state, identity)
        if step is None or step.context_id != self.context_id or step.execution is None:
            raise ContextAccessDenied("Defining source belongs to a different Context")
        return {"step_id": str(identity)}

    async def _read_canonical_code(
        self, prepared: _PreparedCanonicalCode | _PreparedNativeCanonicalCode
    ) -> JsonValue:
        async with self.coordinator.hold():
            state = await self._validate_prepared_read_source(
                prepared.call_operation_id, RunOperation.CANONICAL_CODE.value
            )
            read = self._context_read_requirement()
            await self._require_permissions_held(
                (read,), ownership=(read,), reason="Read the prepared Context code"
            )
            if state.record.context_id != self.context_id:
                raise ContextAccessDenied("Canonical source belongs to another Context")
            defined_at: JsonObject = (
                {}
                if prepared.created_step_id is None
                else {
                    "defined_at": self._canonical_source_reference(
                        state, prepared.created_step_id
                    )
                }
            )
            if isinstance(prepared, _PreparedNativeCanonicalCode):
                record = state.code_runs.record(prepared.code_run_id)
                if (
                    state.record.context_id != prepared.owner_context_id
                    or prepared.owner_context_id != self.context_id
                    or record is None
                    or record.claim_id != prepared.claim_id
                    or record.submitted_message_id != prepared.submitted_message_id
                ):
                    raise ContextAccessDenied(
                        "Prepared canonical source ownership changed"
                    )
                submitted = await self.contexts.get_message(
                    prepared.owner_context_id, prepared.submitted_message_id
                )
                payload = None if submitted is None else submitted[2].data
                if (
                    not isinstance(payload, CodeRunSubmitted)
                    or payload.context_id != prepared.owner_context_id
                    or payload.code_run_id != prepared.code_run_id
                ):
                    raise ContextAccessDenied(
                        "Canonical source submission ownership changed"
                    )
                return {
                    "code_run_id": str(prepared.code_run_id),
                    "title": record.title,
                    "canonical_code": payload.canonical_code,
                    **defined_at,
                }
            step = legacy_steps.find_step(state, prepared.step_id)
            if (
                step is None
                or step.context_id != prepared.owner_context_id
                or step.context_id != self.context_id
                or step.run_id != prepared.owner_run_id
                or step.execution is None
            ):
                raise ContextAccessDenied("Prepared canonical source ownership changed")
            return {
                "step_id": str(prepared.step_id),
                "canonical_code": step.execution.canonical_code,
                **defined_at,
            }

    async def _validate_prepared_read_source(
        self, operation_id: OperationId, name: str
    ) -> ContextState:
        self.coordinator.require_held()
        state = await self._validate_source()
        if (
            operation_id != self.operation_id
            or str(self._source(state).request.name) != name
        ):
            raise ContextAccessDenied(
                "Prepared read belongs to another source operation"
            )
        return state

    async def prepare_operation(
        self,
        operation: OperationOperation | RunOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        if (
            ctx.context_id != self.context_id
            or ctx.run_id != self.origin_run_id
            or ctx.operation_id != self.operation_id
            or ctx.step_id != self.origin_step_id
            or ctx.instance_id != LOCAL_INSTANCE_ID
        ):
            raise ContextAccessDenied("Operation preparation has another caller")
        async with self.coordinator.hold():
            state = await self.validate(operation.value, arguments)
            if operation is RunOperation.CANONICAL_CODE:
                code = await self._prepare_canonical_code_held(state, arguments)
                read = self._context_read_requirement()

                async def read_code(
                    prepared: _PreparedCanonicalCode | _PreparedNativeCanonicalCode,
                    _execution: StepKernelCtx,
                ) -> JsonValue:
                    return await self._read_canonical_code(prepared)

                return PreparedEffect(
                    provider_input=code,
                    _execute=read_code,
                    requirements=(read,),
                    ownership=(read,),
                )
            result = await self._prepare_operation_result_held(
                state, arguments, operation
            )
            read = self._operation_result_requirement(result)
            context_read = self._context_read_requirement()

        async def read_result(
            prepared: _PreparedOperationResult, _execution: StepKernelCtx
        ) -> JsonValue:
            return await self._read_operation_result(prepared)

        return PreparedEffect(
            provider_input=result,
            _execute=read_result,
            requirements=(context_read, read),
            ownership=(context_read, read),
        )

    async def _validate_source(self) -> ContextState:
        # Preparation and the permission check run before the effect barrier,
        # while the operation is still REQUEST_COMMITTED.
        state = await self._admitted_preparation()
        source = self._source(state)
        arguments = resolve_json_value(
            source.request.arguments,
            repository=FilesystemPythonValueRepository(
                context_store_root(self.instance_root, self.context_id)
            ),
        )
        if not isinstance(arguments, dict):
            raise ValueError("Recorded operation requires object arguments")
        await self.validate(str(source.request.name), arguments)
        return state

    def _communication(
        self, files: tuple[ResourceId, ...] = ()
    ) -> RunCommunicationOperations:
        state = self.snapshot()
        operation = _live_calls(state).require(self.operation_id)
        return RunCommunicationOperations(
            self,
            self.services.filesystem_projection,
            files,
            self.services.im_admission,
            # A Step's call states its operation once it asked; a CodeRun has
            # no other identity, so its calls always do.
            operation_origin=(
                None
                if operation.authorization is None and self.origin_run_id is not None
                else operation_source(
                    state,
                    operation,
                    goal_epoch=self._goal_epoch(state)
                    if operation.authorization is None
                    else operation.authorization.goal_epoch,
                )
            ),
        )

    def _interactions(self) -> RunInteractionOperations:
        return RunInteractionOperations(
            self,
            self._communication(),
            self.services.interaction_support,
            self.services.live_permissions,
            self.services.requester_targets,
        )

    async def prepare_plugin(
        self, operation: PluginOperation, request: PluginRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Plugin canonical source proof",
        )
        async with self.coordinator.hold():
            await self.validate(operation.value, arguments)
        return await self.services.plugin_agent.prepare(
            operation=operation,
            request=request,
            caller=self.caller,
            ctx=ctx,
            filesystem_projection=self.services.filesystem_projection,
        )

    async def skill(
        self, operation: SkillOperation, arguments: JsonObject
    ) -> JsonValue:
        async with self.coordinator.hold():
            await self.validate(operation.value, arguments)
        return await self.services.plugin_agent.execute_skill(
            operation=operation,
            arguments=arguments,
            caller=self.caller,
        )

    async def python_value_fingerprint(self, reference: PythonValueRef) -> str:
        repository = FilesystemPythonValueRepository(
            context_store_root(self.instance_root, self.context_id)
        )
        return await to_thread.run_sync(repository.fingerprint, reference)

    def _require_recorded_user_reply(
        self, state: ContextState, arguments: JsonObject
    ) -> None:
        if (
            self.origin_run_id is not None
            and self._source(state).request.tool_name == "channel.reply"
            and answers_a_person(arguments, state.communication)
        ):
            require_held_user_reply(
                owner=self.context_id,
                sender_endpoint_id=run_by_id(
                    state, self.run_id
                ).responsible_endpoint_id,
                arguments=arguments,
                bindings=self.mailbox_handle_bindings,
                communication=state.communication,
            )

    async def prepare_channel(
        self,
        operation: ChannelOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        async def admit() -> tuple[ContextId | None, ContextId | None]:
            state = await self.validate(operation.value, arguments)
            if operation is not ChannelOperation.SEND:
                return None, None
            self._require_recorded_user_reply(state, arguments)
            intent = ChannelSendIntent.model_validate(arguments)
            if not state.communication.is_member(
                intent.channel_id, caller_endpoint(state, self.caller)
            ):
                raise ContextAccessDenied(
                    "Context sender is not a member of its Channel"
                )
            # A reply on a Channel another Context owns is a message to it.
            owner = channel_owner_context(state, intent.channel_id)
            if owner == self.context_id:
                return None, None
            return owner, owner

        async def prepare_held(
            owner: ContextId | None, _restored: ContextState | None
        ) -> tuple[PreparedEffectPort, bool]:
            """The prepared effect, and whether it posts into another Context."""

            if owner is None:
                return (
                    await self._communication().prepare_channel(
                        operation, arguments, ctx, instance_root=self.instance_root
                    ),
                    False,
                )
            intent = ChannelSendIntent.model_validate(arguments)
            target = await self.services.context_messages.inspect_channel(
                self.caller, intent, expected_owner=owner
            )
            (
                requirements,
                ownership,
                targets,
                members,
            ) = await channel_target_requirements(
                StepChannelTargetAuthority(ctx),
                channel_owner=owner,
                channel_id=intent.channel_id,
                sender_endpoint_id=target.sender_endpoint_id,
                endpoints=target.endpoints,
                level=PermissionLevel.READ_WRITE,
            )
            return (
                PreparedEffect(
                    provider_input=PreparedCrossContextChannelSend(
                        intent=intent,
                        target_context_id=owner,
                        targets=targets,
                        members=members,
                        requirements=requirements,
                        ownership=ownership,
                    ),
                    _execute=self._execute_cross_context_channel_send,
                    requirements=requirements,
                    ownership=ownership,
                ),
                True,
            )

        (
            prepared,
            cross_context,
        ) = await deliver_to_workspace(
            self.coordinator.hold,
            self.services.context_messages.workspace_sender(self.caller),
            admit,
            prepare_held,
        )
        if cross_context:
            return prepared

        async def execute(
            _caller: ContextCaller, execution: StepKernelCtx
        ) -> SyscallResult | JsonValue:
            async with self.coordinator.hold():
                await self._validate_source()
                await self._require_permissions_held(
                    prepared.requirements,
                    reason="Execute the exact prepared Channel effect",
                    ownership=prepared.ownership,
                    disclosure=prepared.disclosure,
                )
                return await prepared.invoke(execution)

        return PreparedEffect(
            provider_input=self.caller,
            _execute=execute,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            disclosure=prepared.disclosure,
            target_evidence=prepared.target_evidence,
        )

    async def _execute_cross_context_channel_send(
        self, prepared: PreparedCrossContextChannelSend, ctx: StepKernelCtx
    ) -> JsonValue:
        async def admit() -> tuple[None, ContextId]:
            await self._validate_source()
            return None, prepared.target_context_id

        async def send_held(
            _admitted: None, _restored: ContextState | None
        ) -> JsonObject | None:
            await self._validate_source()
            await self._require_permissions_held(
                prepared.requirements,
                reason="Execute the exact prepared Channel effect",
                ownership=prepared.ownership,
            )
            await self._communication().require_delivery_accounts(ctx, prepared.targets)
            from_code = self.origin_run_id is None
            if from_code and self.sources is not None:
                await self.sources.confirm_held()
            return await self.services.context_messages.send_channel(
                self.caller,
                prepared.intent,
                expected_owner=prepared.target_context_id,
                delivery_targets=prepared.targets,
                expected_members=prepared.members,
                publications=self.services.submission_files if from_code else None,
            )

        result = await deliver_to_workspace(
            self.coordinator.hold,
            self.services.context_messages.workspace_sender(self.caller),
            admit,
            send_held,
        )
        if result is None:
            raise ContextAccessDenied(
                "Prepared Channel no longer has its referenced owner"
            )
        return result

    async def attach_im_session_for_activation(
        self,
        arguments: JsonObject,
        *,
        session: IMDiscoveredSession,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        async with self.coordinator.hold():
            await self.validate("im.activate_for_context", arguments)
            if arguments != {
                "platform": session.platform,
                "name": session.name,
                "chat_id": session.session_id,
                "greeting": arguments.get("greeting"),
            }:
                raise ContextAccessDenied(
                    "IM activation session does not match its recorded profile"
                )
            return await self._communication().activation_binding(session, account, ctx)

    async def post_setup_person_greeting(
        self,
        arguments: JsonObject,
        *,
        person: str,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
    ) -> IMActivationDelivery:
        async with self.coordinator.hold():
            await self.validate("im.activate_for_context", arguments)
            if (
                arguments.get("platform") != account.platform
                or arguments.get("name") != account.profile_name
            ):
                raise ContextAccessDenied("Setup-person source names another account")
            if arguments.get("chat_id") is not None:
                raise ContextAccessDenied(
                    "Setup-person activation cannot replace an explicit conversation"
                )
            if (
                await resolve_im_account(
                    ctx, platform=account.platform, name=account.profile_name
                )
                != account
            ):
                raise ContextAccessDenied(
                    "Setup-person account changed after preparation"
                )
            _service, config = await read_im_profiles(ctx, account.platform)
            if not any(
                profile.name == account.profile_name
                and profile.enabled
                and profile.setup_principal == person
                for profile in config.profiles
            ):
                raise ContextAccessDenied(
                    "Setup-person activation requires its verified counterpart"
                )
            greeting = arguments.get("greeting")
            if not isinstance(greeting, str) or not greeting.strip():
                raise ValueError("Activation requires a non-empty caller greeting")
            return await self._communication().post_setup_person_greeting(
                person=person,
                text=greeting,
                account=account,
            )

    def setup_conversations(
        self, account: MessagingAccountPermissionObject
    ) -> tuple[IMDiscoveredSession, ...]:
        return self._communication().setup_conversations(account)

    def setup_person_for_conversation(
        self,
        account: MessagingAccountPermissionObject,
        chat_id: str,
    ) -> str | None:
        return self._communication().setup_person_for_conversation(account, chat_id)

    def context_secret_revisions(self) -> Mapping[str, SecretRevision]:
        return context_secret_revisions(self.snapshot())

    async def accepted_channel_send_result(
        self, arguments: JsonObject
    ) -> JsonObject | None:
        state = self.snapshot()
        source = self._source(state)
        require_recorded_call(
            source.request,
            SyscallName(ChannelOperation.SEND.value),
            arguments,
            secret_parameters=await self._secret_parameters(
                ChannelOperation.SEND.value
            ),
            repository=FilesystemPythonValueRepository(
                context_store_root(self.instance_root, self.context_id)
            ),
        )
        return await self._communication().accepted_channel_send_result(arguments)

    def im_session_binding(
        self, *, platform: str, name: str, chat_id: str
    ) -> IMSessionBinding:
        self._source(self.snapshot())
        return self._communication().im_session_binding(
            platform=platform, name=name, chat_id=chat_id
        )

    def im_session_of_channel(self, channel_id: str) -> str | None:
        self._source(self.snapshot())
        return self._communication().im_session_of_channel(channel_id)

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        self._source(self.snapshot())
        return self._communication().owned_message_delivery(
            channel_id=channel_id, identity=identity
        )

    async def post_owned_message(
        self,
        *,
        channel_id: str,
        identity: str,
        text: str,
        account: MessagingAccountPermissionObject,
    ) -> SentMessageDelivery:
        async with self.coordinator.hold():
            await self._validate_source()
            return await self._communication().post_owned_message(
                channel_id=channel_id, identity=identity, text=text, account=account
            )

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        async with self.coordinator.hold():
            await self._validate_source()
            return await self._communication().submit_outbound_email(intent)

    async def stage_attachments(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment, ...]:
        if not files:
            return ()
        if self.coordinator.held_by_current_task():
            staged = await self._read_attachment_sources_held(files)
        else:
            async with self.coordinator.hold():
                staged = await self._read_attachment_sources_held(files)
        attachments = []
        for index, item in enumerate(staged):
            if isinstance(item, ResourceAttachment):
                attachments.append(item)
                continue
            resource_id = await self.services.resources.register(
                idempotency_key=IdempotencyKey(
                    f"{self.operation_id}:attachment:{index}"
                ),
                data=item.content,
                media_type=item.media_type,
                occurred_at=self.clock(),
            )
            attachments.append(
                ResourceAttachment(resource_id=resource_id, name=item.name)
            )
        if self.coordinator.held_by_current_task():
            await self._validate_source()
        else:
            async with self.coordinator.hold():
                await self._validate_source()
        return tuple(attachments)

    async def _read_attachment_sources_held(
        self, files: tuple[str, ...]
    ) -> tuple[ResourceAttachment | SubmissionFile, ...]:
        await self._validate_source()
        staged: dict[str, ResourceAttachment | SubmissionFile] = {}
        for path in dict.fromkeys(files):
            if path.startswith("result:"):
                staged[path] = await self.services.context_messages.result_attachment(
                    self.caller, MessageId(path.removeprefix("result:"))
                )
            else:
                item = await self._submission_files().read_held(self.caller, path)
                staged.setdefault(item.canonical_path or path, item)
        return tuple(staged.values())

    async def work_result_files(
        self, files: tuple[str, ...], command_id: CommandId
    ) -> tuple[PublicationFile, ...]:
        if files and self.sources is not None:
            # Registering the files is already an effect.
            await self.sources.confirm_held()
        if self.coordinator.held_by_current_task():
            staged = await self._stage_workdir_files_held(files)
        else:
            async with self.coordinator.hold():
                staged = await self._stage_workdir_files_held(files)
        canonical = {}
        for path, content in zip(files, staged, strict=True):
            canonical.setdefault(content.canonical_path or path, content)
        attachments = []
        for index, (path, content) in enumerate(canonical.items()):
            resource_id = await self.services.resources.register(
                idempotency_key=IdempotencyKey(f"{command_id}:result:{index}"),
                data=content.content,
                media_type=content.media_type,
                occurred_at=self.clock(),
            )
            attachments.append(
                PublicationFile(
                    path=path,
                    resource=SubmittedResource(
                        resource_id=resource_id,
                        name=content.name,
                        location=content.location,
                    ),
                )
            )
        return tuple(attachments)

    def _submission_files(self) -> SubmissionFileReader:
        reader = self.services.submission_files
        if reader is None:
            raise PermissionError(
                "Only a call of code reads the files its process holds"
            )
        return reader

    async def _stage_workdir_files_held(
        self, files: tuple[str, ...]
    ) -> tuple[SubmissionFile, ...]:
        self.coordinator.require_held()
        await self._validate_source()
        return tuple(
            [
                await self._submission_files().read_held(self.caller, path)
                for path in files
            ]
        )

    async def prepare_event(
        self, operation: EventOperation, request: EventRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Event canonical source proof",
        )
        async with self.coordinator.hold():
            state = await self.validate(operation.value, arguments)
            read = PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
                ),
                level=PermissionLevel.READ,
            )
            await self._require_permissions_held(
                (read,),
                ownership=(read,),
                reason="Read the actual Context event and credential declarations",
            )
            queries = self.services.configurations
            if queries is None:
                raise RuntimeError(
                    "Event preparation requires current configuration metadata"
                )
            configuration = queries.resolve_lineage(
                await queries.lineage_for_held(state)
            )
            bindings = NamedSecretBindings(
                {
                    str(item.name): SecretBindingMetadata(
                        name=item.name,
                        owner=IMProfileOwner.context(item.origin.context_id),
                        binding_identity=item.binding.binding_identity,
                    )
                    for item in configuration.secrets
                    if item.binding is not None
                }
            )
            webhooks = RunWebhookOperations(
                self,
                instance_state=self.services.instance_state,
                plugin_agent=self.services.plugin_agent,
                secrets=ContextWebhookSecrets(
                    self,
                    messages=self.contexts,
                    settings=self.services.settings,
                    bindings=bindings,
                ),
                public_base_url=self.services.public_base_url,
                endpoint_limit=self.services.endpoint_limit,
                deliveries_per_minute=self.services.deliveries_per_minute,
            )
            prepared = await RunEventOperations(
                self, webhooks=webhooks, file_sources=self.services.file_sources
            ).prepare(operation, request, ctx)

        async def execute(
            _request: EventRequest, execution: StepKernelCtx
        ) -> SyscallResult | JsonValue:
            async with self.coordinator.hold():
                await self._validate_source()
                await self._require_permissions_held(
                    prepared.requirements,
                    reason="Execute the exact prepared Context subscription effect",
                    ownership=prepared.ownership,
                    disclosure=prepared.disclosure,
                    refusal_aliases=prepared.refusal_aliases,
                    display=prepared.display,
                )
                return await prepared.invoke(execution)

        return PreparedEffect(
            provider_input=request,
            _execute=execute,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            disclosure=prepared.disclosure,
            target_evidence=prepared.target_evidence,
            refusal_aliases=prepared.refusal_aliases,
            _close=prepared.close,
            display=prepared.display,
        )

    async def prepare_interaction(
        self, operation: InteractionOperation, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        async with self.coordinator.hold():
            await self.validate(operation.value, arguments)
            prepared = await self._interactions().prepare(operation, arguments, ctx)
        value = prepared.provider_input
        if (
            not isinstance(value, PreparedInteractionQuery)
            or operation is not InteractionOperation.GET
            or value.query.settle_seconds == 0
        ):

            async def commit(
                _caller: ContextCaller, execution: StepKernelCtx
            ) -> SyscallResult | JsonValue:
                if self.coordinator.held_by_current_task():
                    return await self._invoke_interaction_held(prepared, execution)
                async with self.coordinator.hold():
                    return await self._invoke_interaction_held(prepared, execution)

            return PreparedEffect(
                provider_input=self.caller,
                _execute=commit,
                requirements=prepared.requirements,
                ownership=prepared.ownership,
                disclosure=prepared.disclosure,
                target_evidence=prepared.target_evidence,
            )

        async def observe(
            query: PreparedInteractionQuery, execution: StepKernelCtx
        ) -> JsonValue:
            subscription = self.contexts.subscribe(self.context_id)

            async def read() -> JsonValue:
                while True:
                    async with self.coordinator.hold():
                        await self._validate_source()
                        await execution.require_permissions(
                            prepared.requirements,
                            ownership=prepared.ownership,
                            disclosure=prepared.disclosure,
                            reason="Read this exact retained interaction result",
                        )
                        interactions = self._interactions()
                        result = await interactions.query_result(query, execution)
                        if interactions.lifecycle(query.query)["state"] not in {
                            InteractionRequestLifecycleState.DELIVERY_PENDING,
                            InteractionRequestLifecycleState.AWAITING_RESPONSE,
                        }:
                            return result
                    await subscription.receive()

            try:
                if query.query.settle_seconds is None:
                    return await read()
                with anyio.move_on_after(query.query.settle_seconds):
                    return await read()
                async with self.coordinator.hold():
                    await self._validate_source()
                    await execution.require_permissions(
                        prepared.requirements,
                        ownership=prepared.ownership,
                        disclosure=prepared.disclosure,
                        reason="Read this exact retained interaction result",
                    )
                    return await self._interactions().query_result(query, execution)
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()

        return PreparedEffect(
            provider_input=value,
            _execute=observe,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            disclosure=prepared.disclosure,
            target_evidence=prepared.target_evidence,
        )

    async def _invoke_interaction_held(
        self, prepared: PreparedEffectPort, execution: StepKernelCtx
    ) -> SyscallResult | JsonValue:
        self.coordinator.require_held()
        await self._validate_source()
        await self._require_permissions_held(
            prepared.requirements,
            reason="Execute the exact prepared authenticated interaction",
            ownership=prepared.ownership,
            disclosure=prepared.disclosure,
        )
        return await prepared.invoke(execution)

    def _approval_source_validator(self) -> Callable[[ContextState], None]:
        def validate_approval_source(state: ContextState) -> None:
            validate_live_operation_permission_origin(
                operation_source(
                    state, self._source(state), goal_epoch=self._goal_epoch(state)
                ),
                state,
                require_interactive=False,
            )

        return validate_approval_source

    def _standing_grants(self) -> tuple[AlwaysAllowEntry, ...]:
        """What a person allowed for good, as Settings hold it now."""

        queries = self.services.configurations
        return () if queries is None else queries.security.always_allow

    async def _grant_waiting(
        self, attempt: Callable[[], Awaitable[_Granted]]
    ) -> _Granted:
        async def attempt_or_wait() -> _Granted:
            await self._wait_for_open_card()
            return await attempt()

        return await grant_with_approval(
            coordinator=self.coordinator,
            contexts=self.contexts,
            context_id=self.context_id,
            snapshot=lambda: self.contexts.snapshot(self.context_id),
            validate_source=self._approval_source_validator(),
            standing=self._standing_grants,
            code_end=bound_code_end(self.operation_id),
            note=self._note_pre_effect_authorization,
            attempt=attempt_or_wait,
        )

    async def _wait_for_open_card(self) -> None:
        """Wait on the card this call of code already asked, if it is unanswered.

        A preparation posts the card under its own hold and waits in a later
        attempt. Its code may be cancelled or end between the two, or during
        that attempt, and may then ask nothing: evaluating the permissions
        again would fail a call that only waits. The wait itself decides what
        becomes of a call whose code is gone. A call continued after its code
        ended waits for nothing and is evaluated.
        """

        if bound_code_end(self.operation_id) is None:
            return
        state = await self.contexts.snapshot(self.context_id)
        operation = self._source(state)
        authorization = operation.authorization
        if (
            authorization is None
            or approval_verdict(state, operation) is not AuthorizationVerdict.PENDING
        ):
            return
        asked = tuple(
            (requirement, message_id)
            for message_id in authorization.request_message_ids
            if isinstance(
                content := state.communication.posted_message(message_id).content,
                InteractionRequestContent,
            )
            and isinstance(content.request, ApprovalRequest)
            for requirement in requested_requirements(content.request.permissions)
        )
        raise PermissionRequiredError(
            requirements=tuple(requirement for requirement, _ in asked),
            request_message_ids=tuple(message_id for _, message_id in asked),
        )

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
        """Grant the requirements once, waiting outside the hold for a decision."""

        async def attempt() -> GrantedObject:
            return await self._require_permissions_held(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
            )

        if self.coordinator.held_by_current_task():
            return await attempt()
        return await self._grant_waiting(attempt)

    async def admit_prepared_effect(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
        claim: EffectClaim,
    ) -> GrantedObject:
        """Recheck this effect and append its one execution claim under one hold.

        A missing approval waits outside the hold. The hold ends before the
        caller enters the provider. A denial or a lost claim does not enter.
        """

        async def attempt() -> GrantedObject:
            granted = await self._require_permissions_held(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
            )
            if self.sources is not None:
                await self.sources.confirm_held()
            await claim()
            return granted

        if self.coordinator.held_by_current_task():
            return await attempt()
        if self.sources is not None:
            await self.sources.confirm_pages()
        return await self._grant_waiting(attempt)

    async def _require_permissions_held(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...],
        disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE,
        refusal_aliases: FilesystemRefusalAliases = (),
        display: RequestDisplay | None = None,
    ) -> GrantedObject:
        self.coordinator.require_held()
        state = await self._validate_source()
        operation = state.operations.get(self.operation_id)
        if operation is not None and operation.authorization is not None:
            await complete_recorded_ancestor_reviews(
                state=state,
                operation_id=self.operation_id,
                snapshot=self.contexts.snapshot,
                read_receipt=self.contexts.read_command_receipt,
                get_message=self.contexts.get_message,
                submit=lambda writer_id, command: self.commands.submit_held(
                    writer_id, command, deadline=self.deadline_factory()
                ),
                occurred_at=self.clock(),
            )
        interactions = self._interactions()
        interactions = replace(
            interactions,
            communication=replace(
                interactions.communication,
                operation_origin=operation_source(
                    state,
                    self._source(state),
                    goal_epoch=state.record.permission_goal_epoch,
                ),
            ),
        )
        return unwrap_grant(
            await interactions.grant_permissions(
                requirements,
                reason=reason,
                ownership=ownership,
                disclosure=disclosure,
                refusal_aliases=refusal_aliases,
                display=display,
                revision=self.permission_revision(),
            )
        )

    async def _note_pre_effect_authorization(
        self,
        message_ids: tuple[MessageId, ...],
        state: OperationAuthorizationState,
    ) -> None:
        """Record the wait or the grant while this operation has not entered.

        The note is skipped once the provider barrier has marked EXECUTING.
        A grant keeps the card and goal already stored on the operation.
        """

        if not message_ids:
            return
        snapshot = self.snapshot()
        operation = snapshot.operations.get(self.operation_id)
        if operation is None:
            return
        target = authorization_note_target(
            operation,
            state=state,
            request_message_ids=message_ids,
            goal_epoch=snapshot.record.permission_goal_epoch,
        )
        if target is None:
            return
        noted_ids, goal_epoch = target
        await note_authorization(
            self.submit,
            operation=operation,
            state=state,
            request_message_ids=noted_ids,
            goal_epoch=goal_epoch,
            occurred_at=self.clock(),
        )

    def _provider_search_selection_held(
        self, configuration: BuiltContext, lineage: ContextLineage
    ) -> _ProviderSearchSelection:
        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Provider search requires current configuration")
        if self.origin_run_id is None:
            model_id = configuration.settings.default_model_id
        else:
            run = run_by_id(self.snapshot(), self.origin_run_id)
            model_id = (
                run.driver.model_id or run.configuration.settings.default_model_id
            )
        model = (
            None
            if model_id is None
            else selected_provider_model_metadata(
                self.services.instance_state().settings, model_id
            )
        )
        if model is None:
            raise WebSearchNotConfigured("no model is selected for this Task")
        capability = queries.runtime_for(
            configuration
        ).registry.provider_registry.resolve_capability(
            str(model.configuration.provider),
            chain=contribution_owner_chain(
                context_lineage=tuple(node.context_id for node in lineage.nodes)
            ),
        )
        if capability is None or capability.search_executor is None:
            raise WebSearchNotConfigured(
                "the selected model's provider offers no search"
            )
        route = capability.prepare_search_route(model.configuration)
        return _ProviderSearchSelection(
            model=model,
            capability=capability,
            route=route,
            target=selected_model_service_object(LOCAL_INSTANCE_ID, model),
        )

    def _service_credentials_held(
        self,
        target: ServicePermissionObject,
        configuration: BuiltContext,
        lineage: ContextLineage,
    ) -> SelectedServiceCredentials:
        keyed = self._configured_search_service_held(configuration, lineage)
        if keyed is not None:
            if target != keyed.target:
                raise PermissionError("The configured keyed service changed")
            return SelectedServiceCredentials(keyed.target, (keyed.credential,))
        selected = self._provider_search_selection_held(configuration, lineage)
        if target != selected.target:
            raise PermissionError("The selected model service changed")
        if selected.model.configuration.args.get("auth_file"):
            raise ProviderSearchError(
                "Provider authentication files require captured File authority",
                retryable=False,
            )
        if (
            selected.capability.credential_mode
            is ProviderCredentialMode.LOCAL_SUBSCRIPTION
        ):
            if selected.capability.search_credential_preparer is None:
                raise ProviderSearchError(
                    "Selected provider login credential authority is unavailable",
                    retryable=False,
                )
            return SelectedServiceCredentials(
                selected.target, (), selected.model.model_id
            )
        credential = selected.model.api_key_binding
        if selected.capability.requires_api_key and credential is None:
            raise WebSearchNotConfigured("the selected model's provider key is not set")
        return SelectedServiceCredentials(
            selected.target,
            () if credential is None else (credential,),
            selected.model.model_id,
        )

    def _search_implementation_held(
        self,
        configuration: BuiltContext,
        lineage: ContextLineage,
        provider_name: str | None,
    ) -> SearchImplementationPin:
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Search requires current configuration")
        registry = queries.runtime_for(configuration).registry
        registration = (
            None
            if provider_name is None
            else registry.provider_registry.resolve_registration(
                provider_name,
                chain=contribution_owner_chain(
                    context_lineage=tuple(node.context_id for node in lineage.nodes)
                ),
            )
        )
        if provider_name is not None and registration is None:
            raise ContextAccessDenied("Search provider registration is absent")
        candidates = tuple(
            item
            for item in configuration.plugins
            if item.binding is not None
            and (
                item.name == "tool-web"
                if registration is None
                else PluginInstanceKey(
                    owner_kind=OwnerScopeKind.CONTEXT,
                    owner_id=item.origin.context_id,
                    name=item.name,
                    plugin_version=item.binding.version,
                ).registry_key
                == registration.owner
                and registration.scope
                == (OwnerScopeKind.CONTEXT, item.origin.context_id)
            )
        )
        if len(candidates) != 1 or candidates[0].binding is None:
            raise ContextAccessDenied(
                "Search implementation has no exact native binding"
            )
        item = candidates[0]
        binding = item.binding
        if binding is None:
            raise ContextAccessDenied("Search binding is absent")
        package = registry.plugin_package(item.name, binding.version)
        if package is None or package.content_digest != binding.content_digest:
            raise ContextAccessDenied("Search package differs from its native binding")
        return SearchImplementationPin(
            owner=IMProfileOwner.context(item.origin.context_id),
            binding=binding,
            spec_name=None if registration is None else registration.spec.name,
        )

    def _search_admission_held(
        self,
        configuration: BuiltContext,
        lineage: ContextLineage,
    ) -> SearchAdmission:
        keyed = self._configured_search_service_held(configuration, lineage)
        if keyed is not None:
            return ConfiguredSearchAdmission(
                service=keyed.target,
                bindings=(keyed.credential,),
                provider=keyed.provider,
                implementation=self._search_implementation_held(
                    configuration, lineage, None
                ),
            )
        selected = self._provider_search_selection_held(configuration, lineage)
        credentials = self._service_credentials_held(
            selected.target, configuration, lineage
        )
        return ModelSearchAdmission(
            service=selected.target,
            bindings=credentials.bindings,
            model_id=selected.model.model_id,
            definition_message_id=selected.model.definition_message_id,
            provider_name=str(selected.model.configuration.provider),
            implementation=self._search_implementation_held(
                configuration, lineage, str(selected.model.configuration.provider)
            ),
        )

    @staticmethod
    def _search_requirements(
        admission: SearchAdmission,
    ) -> tuple[PermissionRequirement, ...]:
        return (
            PermissionRequirement(object=admission.service, level=PermissionLevel.READ),
            *(
                PermissionRequirement(
                    object=secret_binding_object(LOCAL_INSTANCE_ID, binding),
                    level=PermissionLevel.READ,
                )
                for binding in admission.bindings
            ),
        )

    @staticmethod
    def _search_disclosure(admission: SearchAdmission) -> PermissionDisclosureContext:
        return (
            PermissionDisclosureContext(
                kind=PermissionDisclosure.MODEL_CONFIGURATION,
                model_id=admission.model_id,
            )
            if isinstance(admission, ModelSearchAdmission)
            else PUBLIC_PERMISSION_DISCLOSURE
        )

    async def prepare_search_service(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        if self.coordinator.held_by_current_task():
            return await self._prepare_search_service_held(provider)
        async with self.coordinator.hold():
            return await self._prepare_search_service_held(provider)

    async def _prepare_search_service_held(
        self, provider: WebSearchProvider
    ) -> ConfiguredSearchAdmission:
        self.coordinator.require_held()
        await self._read_web_search_service_held(provider)
        state = await self._validate_source()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Search requires current configuration")
        lineage = await queries.lineage_for_held(state)
        admission = self._search_admission_held(
            await queries.prepared_lineage(lineage), lineage
        )
        if (
            not isinstance(admission, ConfiguredSearchAdmission)
            or admission.provider != provider
        ):
            raise ContextAccessDenied("Configured search selection changed")
        await self._require_permissions_held(
            self._search_requirements(admission),
            ownership=(),
            reason="Use the actual configured search service",
        )
        return admission

    async def submit_search_handle(
        self,
        submission: HandleOperationSubmission,
        admission: SearchAdmission,
    ) -> None:
        async with self.coordinator.hold():
            state = await self._validate_source()
            if submission.operation != "web.search":
                raise ContextAccessDenied("Search admission requires a search Handle")
            source = self._source(state)
            if source.request.name != SyscallName(WEB_SEARCH_START):
                raise ContextAccessDenied(
                    "Search admission requires an actual search source"
                )
            queries = self.services.configurations
            if queries is None:
                raise RuntimeError("Search requires current configuration")
            lineage = await queries.lineage_for_held(state)
            actual = self._search_admission_held(
                await queries.prepared_lineage(lineage), lineage
            )
            if actual != admission:
                raise ContextAccessDenied(
                    "Search source changed before native submission"
                )
            if state.operations.get(submission.operation_id) is not None:
                raise ContextAccessDenied("Search Handle identity is already recorded")
            await self._require_permissions_held(
                self._search_requirements(actual),
                ownership=(),
                reason="Admit this exact native search operation",
                disclosure=self._search_disclosure(actual),
            )
            await self._submit_handle_held(submission, actual)

    def _require_native_search_current(
        self,
        record: NativeOperationRecord,
        lineage: ContextLineage,
        requirements: tuple[PermissionRequirement, ...],
        disclosure: PermissionDisclosureContext,
    ) -> None:
        admission = record.host_admission
        if not isinstance(
            admission, (ConfiguredSearchAdmission, ModelSearchAdmission)
        ) or not set(requirements).issubset(set(self._search_requirements(admission))):
            raise ContextAccessDenied(
                "Native search admission does not cover these exact objects"
            )
        context_read = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
            ),
            level=PermissionLevel.READ,
        )
        decision = resolve_context_permissions(
            lineage,
            (context_read, *requirements),
            goal_epoch=lineage.nodes[-1].permission_goal_epoch,
            # Historical source admission never grants service or secret use.
            ownership=(context_read,),
        )
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                disclosure=disclosure,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        if not decision.permits_effect:
            raise PermissionUnavailableError(
                decision.missing,
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                disclosure=disclosure,
            )

    async def _search_handle_held(
        self, operation_id: OperationId
    ) -> NativeOperationRecord:
        self.coordinator.require_held()
        state = await self.contexts.snapshot(self.context_id)
        record = state.operations.get(operation_id)
        if (
            record is None
            or not isinstance(record, NativeOperationRecord)
            or not isinstance(
                record.host_admission, (ConfiguredSearchAdmission, ModelSearchAdmission)
            )
            or record.host_source_operation_id != self.operation_id
            or record.context_id != self.context_id
            or record.run_id != self.origin_run_id
            or record.origin != self.operation_origin
            or state.operations.origin_step_id(record) != self.origin_step_id
            or record.request.name != SyscallName("web.search")
        ):
            raise ContextAccessDenied(
                "Search requires its exact executing native Handle"
            )
        admission = record.host_admission
        if not isinstance(admission, (ConfiguredSearchAdmission, ModelSearchAdmission)):
            raise ContextAccessDenied("Native search admission is absent")
        requirements = self._search_requirements(admission)
        disclosure = self._search_disclosure(admission)
        if (
            record.phase is not OperationPhase.EXECUTING
            or state.record.lifecycle is not ContextLifecycle.OPEN
        ):
            raise PermissionUnavailableError(
                requirements,
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                disclosure=disclosure,
            )
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Search requires current configuration")
        lineage = await queries.lineage_for_held(state)
        try:
            actual = self._search_admission_held(
                await queries.prepared_lineage(lineage), lineage
            )
        except (PermissionError, SecretNotBoundError, WebSearchNotConfigured):
            raise PermissionUnavailableError(
                requirements,
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                disclosure=disclosure,
            ) from None
        if actual != admission:
            raise PermissionUnavailableError(
                requirements,
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                disclosure=disclosure,
            )
        self._require_native_search_current(
            record,
            lineage,
            self._search_requirements(actual),
            self._search_disclosure(actual),
        )
        return record

    async def materialize_search_handle(
        self, operation_id: OperationId
    ) -> SecretResolverPort:
        async with self.coordinator.hold():
            record = await self._search_handle_held(operation_id)
            admission = record.host_admission
            if not isinstance(
                admission, (ConfiguredSearchAdmission, ModelSearchAdmission)
            ):
                raise ContextAccessDenied("Search admission is absent")
            return await self._materialize_secrets_held(
                SecretMaterializationRequest(
                    bindings=admission.bindings, service=admission.service
                ),
                admitted=record,
            )

    async def prepare_provider_search(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        if self.coordinator.held_by_current_task():
            return await self._prepare_provider_search_held(selected, host_egress)
        async with self.coordinator.hold():
            return await self._prepare_provider_search_held(selected, host_egress)

    async def _prepare_provider_search_held(
        self,
        selected: SelectedProviderModelMetadata,
        host_egress: HostConfiguredEgressFactory,
    ) -> PreparedProviderSearchPort:
        self.coordinator.require_held()
        state = await self._validate_source()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Provider search requires current configuration")
        read = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
            ),
            level=PermissionLevel.READ,
        )
        await self._require_permissions_held(
            (read,), ownership=(read,), reason="Read the actual selected model service"
        )
        lineage = await queries.lineage_for_held(state)
        configuration = await queries.prepared_lineage(lineage)
        if self._configured_search_service_held(configuration, lineage) is not None:
            raise PermissionError(
                "An explicitly selected keyed service cannot fall back"
            )
        actual = self._provider_search_selection_held(configuration, lineage)
        if selected != actual.model:
            raise PermissionError(
                "The selected model changed before search preparation"
            )
        credentials = self._service_credentials_held(
            actual.target, configuration, lineage
        )
        requirements = (
            PermissionRequirement(object=actual.target, level=PermissionLevel.READ),
            *(
                PermissionRequirement(
                    object=secret_binding_object(LOCAL_INSTANCE_ID, binding),
                    level=PermissionLevel.READ,
                )
                for binding in credentials.bindings
            ),
        )
        await self._require_permissions_held(
            requirements,
            ownership=(),
            reason="Use the actual model's declared search service",
            disclosure=PermissionDisclosureContext(
                kind=PermissionDisclosure.MODEL_CONFIGURATION,
                model_id=actual.model.model_id,
            ),
        )
        if (
            self._provider_search_selection_held(
                await queries.prepared_lineage(lineage), lineage
            )
            != actual
        ):
            raise PermissionError("Provider search changed during admission")

        admission = self._search_admission_held(configuration, lineage)
        if not isinstance(admission, ModelSearchAdmission):
            raise ContextAccessDenied("Provider search selection changed")
        private_presentation = (
            actual.route.api_base,
            actual.route.endpoint_identity,
            *(str(binding.name) for binding in credentials.bindings),
            *(str(binding.binding_identity) for binding in credentials.bindings),
        )
        used_credentials: list[str] = []

        async def invoke(
            operation_id: OperationId,
            query: str,
            num_results: int,
            deadline: LocalDeadline | None,
        ) -> tuple[ProviderSearchRow, ...]:
            async def require_source_held() -> NativeOperationRecord:
                record = await self._search_handle_held(operation_id)
                if record.host_admission != admission:
                    raise ContextAccessDenied(
                        "Provider port does not match this native Handle"
                    )
                arguments = record.request.arguments
                if not isinstance(arguments, dict):
                    raise ContextAccessDenied("Native search identity is absent")
                identity = WebSearchIdentity.model_validate(arguments.get("identity"))
                if identity.query != query:
                    raise ContextAccessDenied(
                        "Provider query differs from its native Handle"
                    )
                current_state = await self.contexts.snapshot(self.context_id)
                current_lineage = await queries.lineage_for_held(current_state)
                current = await queries.prepared_lineage(current_lineage)
                if (
                    self._provider_search_selection_held(current, current_lineage)
                    != actual
                ):
                    raise PermissionError("Prepared provider search source changed")
                return record

            async def admit_credential_resend() -> None:
                async with self.coordinator.hold():
                    await require_source_held()

            async with self.coordinator.hold():
                record = await require_source_held()
                resolver = await self._materialize_secrets_held(
                    SecretMaterializationRequest(
                        bindings=credentials.bindings, service=actual.target
                    ),
                    admitted=record,
                )
                value = (
                    None
                    if not credentials.bindings
                    else resolver.resolve(str(credentials.bindings[0].name))
                )
            if value is not None and value not in used_credentials:
                used_credentials.append(value)
            executor = actual.capability.search_executor
            if executor is None:
                raise RuntimeError("The admitted provider search has no executor")
            try:
                if (
                    actual.capability.credential_mode
                    is ProviderCredentialMode.LOCAL_SUBSCRIPTION
                ):
                    preparer = actual.capability.search_credential_preparer
                    if preparer is None:
                        raise RuntimeError(
                            "The admitted login credential producer is absent"
                        )
                    # The provider binds this read to the admitted request.
                    # Its credential resend must recheck the same native source.
                    materialized = await preparer(actual.model.configuration)
                    executor = materialized.executor
                    for form in materialized.mask.forms:
                        if form not in used_credentials:
                            used_credentials.append(form)
                rows = await executor(
                    ProviderSearchRequest(
                        query=query,
                        num_results=num_results,
                        egress=host_egress,
                        model=actual.route.model,
                        api_base=actual.route.api_base,
                        api_key=value,
                        deadline=deadline,
                        admit_credential_resend=admit_credential_resend,
                    )
                )
            except (PermissionDeniedError, PermissionUnavailableError):
                # Preserve the Host's structured admission refusal.
                raise
            except Exception as error:
                while isinstance(error, SecretMaskedError):
                    for form in error.mask.forms:
                        if form not in used_credentials:
                            used_credentials.append(form)
                    error = error.error
                mask = secret_mask((*private_presentation, *used_credentials))
                if mask:
                    raise SecretMaskedError(error, mask) from None
                raise
            mask = secret_mask((*private_presentation, *used_credentials))
            return tuple(
                ProviderSearchRow(
                    title=mask.text(row.title),
                    url=mask.text(row.url),
                    snippet=None if row.snippet is None else mask.text(row.snippet),
                )
                for row in rows
            )

        return _PreparedProviderSearch(actual.target, admission, invoke)

    def _configured_search_service_held(
        self, configuration: BuiltContext, lineage: ContextLineage
    ) -> PreparedWebSearchService | None:
        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Search preparation requires current configuration")
        return select_configured_search_service(
            configuration,
            lineage=lineage,
            instance=self.services.instance_state(),
            inheritance_units=queries.runtime_for(
                configuration
            ).registry.plugin_config_inheritance_units("tool-web"),
        )

    async def read_web_search_service(
        self, provider: WebSearchProvider
    ) -> PreparedWebSearchService:
        if self.coordinator.held_by_current_task():
            return await self._read_web_search_service_held(provider)
        async with self.coordinator.hold():
            return await self._read_web_search_service_held(provider)

    async def _read_web_search_service_held(
        self, provider: WebSearchProvider
    ) -> PreparedWebSearchService:
        state = await self._validate_source()
        read = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
            ),
            level=PermissionLevel.READ,
        )
        await self._require_permissions_held(
            (read,),
            ownership=(read,),
            reason="Read the actual configured search service",
        )
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Search preparation requires current configuration")
        lineage = await queries.lineage_for_held(state)
        selected = self._configured_search_service_held(
            await queries.prepared_lineage(lineage), lineage
        )
        if selected is None or selected.provider != provider:
            raise PermissionError(
                "Search provider is not the actual configured singleton"
            )
        return selected

    async def read_messaging_secret_bindings(
        self, account: MessagingAccountPermissionObject
    ) -> dict[str, SecretBindingMetadata]:
        if self.coordinator.held_by_current_task():
            return await self._read_messaging_secret_bindings_held(account)
        async with self.coordinator.hold():
            return await self._read_messaging_secret_bindings_held(account)

    async def _read_messaging_secret_bindings_held(
        self, account: MessagingAccountPermissionObject
    ) -> dict[str, SecretBindingMetadata]:
        self.coordinator.require_held()
        state = await self._validate_source()
        read = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
            ),
            level=PermissionLevel.READ,
        )
        await self._require_permissions_held(
            (read,),
            ownership=(read,),
            reason="Read the actual selected messaging profile's credential metadata",
        )
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError(
                "Messaging preparation requires current configuration metadata"
            )
        lineage = await queries.lineage_for_held(state)
        configuration = await queries.prepared_lineage(lineage)
        inheritance_units = queries.runtime_for(
            configuration
        ).registry.plugin_config_inheritance_units(account.platform)
        return select_messaging_secret_bindings(
            account,
            configuration=configuration,
            binding_configuration=self._messaging_binding_configuration_held(
                account, configuration, lineage, inheritance_units
            ),
            instance=self.services.instance_state(),
            inheritance_units=inheritance_units,
        )

    def _messaging_binding_configuration_held(
        self,
        account: MessagingAccountPermissionObject | None,
        configuration: ResolvedContext,
        lineage: ContextLineage,
        inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
    ) -> ResolvedContext | None:
        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError(
                "Messaging credentials require current configuration metadata"
            )
        return select_messaging_binding_configuration(
            account,
            configuration=configuration,
            lineage=lineage,
            inheritance_units=inheritance_units,
            resolve_lineage=queries.resolve_lineage,
        )

    async def resolve_secret_inputs(
        self, tool_name: str, arguments: JsonObject
    ) -> ResolvedSecretArguments | None:
        configurations = self.services.configurations
        if configurations is None:
            return None
        configuration = await self._prepared_configuration(configurations)
        inputs = configurations.runtime_for(
            configuration
        ).registry.resolve_tool_secret_inputs(tool_name)
        # A tool that declares no secret input accepts no reference: the call
        # is refused here rather than running with the reference as text.
        leaves = declared_secret_leaves(arguments, inputs)
        if not leaves:
            return None
        bindings = await self._current_secret_bindings(leaves_secret_names(leaves))
        resolver = await self.materialize_secrets(
            SecretMaterializationRequest(bindings=bindings)
        )
        return fill_secret_leaves(arguments, leaves, resolver, bindings)

    async def _current_secret_bindings(
        self, names: tuple[str, ...]
    ) -> tuple[SecretBindingMetadata, ...]:
        if self.coordinator.held_by_current_task():
            return await self._current_secret_bindings_held(names)
        async with self.coordinator.hold():
            return await self._current_secret_bindings_held(names)

    async def _current_secret_bindings_held(
        self, names: tuple[str, ...]
    ) -> tuple[SecretBindingMetadata, ...]:
        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError(
                "Host secret use requires its canonical configuration reader"
            )
        state = await self._validate_source()
        configuration = queries.resolve_lineage(await queries.lineage_for_held(state))
        instance = self.services.instance_state()
        selected: list[SecretBindingMetadata] = []
        for name in names:
            binding = current_secret_binding(
                name, configuration=configuration, instance=instance
            )
            if binding is None:
                raise SecretNotBoundError(
                    f"Secret reference has no committed binding; name={name!r}"
                )
            selected.append(binding)
        return tuple(selected)

    async def materialize_secrets(
        self, request: SecretMaterializationRequest
    ) -> SecretResolverPort:
        if not request.bindings and request.account is None and request.service is None:
            return materialized_secret_resolver(MaterializedSecretBindings(()))
        if self.coordinator.held_by_current_task():
            return await self._materialize_secrets_held(request)
        async with self.coordinator.hold():
            return await self._materialize_secrets_held(request)

    async def _materialize_secrets_held(
        self,
        request: SecretMaterializationRequest,
        *,
        admitted: NativeOperationRecord | None = None,
    ) -> SecretResolverPort:
        self.coordinator.require_held()
        state = (
            await self._validate_source()
            if admitted is None
            else await self.contexts.snapshot(self.context_id)
        )
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError(
                "Host secret use requires its canonical configuration reader"
            )
        lineage = await queries.lineage_for_held(state)
        configuration = await queries.prepared_lineage(lineage)
        inheritance_units = (
            ()
            if request.account is None
            else queries.runtime_for(
                configuration
            ).registry.plugin_config_inheritance_units(request.account.platform)
        )

        async def authorize(
            requirements: tuple[PermissionRequirement, ...],
            ownership: tuple[PermissionRequirement, ...],
            disclosure: PermissionDisclosureContext,
        ) -> None:
            if admitted is not None:
                self._require_native_search_current(
                    admitted, lineage, requirements, disclosure
                )
            else:
                await self._require_permissions_held(
                    requirements,
                    reason="Use the exact opaque bindings inside this Host effect without exporting values",
                    ownership=ownership,
                    disclosure=disclosure,
                )

        def built(current: ResolvedContext) -> BuiltContext:
            # The same lineage selects the view that was built above.
            if queries.materialized_runtime(current) is None:
                raise PermissionError("The Context closed before its secrets were used")
            return BuiltContext(current)

        def binding_configuration(current: ResolvedContext) -> ResolvedContext | None:
            if request.service is None:
                return self._messaging_binding_configuration_held(
                    request.account, current, lineage, inheritance_units
                )
            selected = self._service_credentials_held(
                request.service, built(current), lineage
            )
            if selected.target.owner.scope is OwnerScopeKind.INSTANCE:
                return None
            for index, node in enumerate(lineage.nodes):
                if node.context_id == selected.target.owner.owner_id:
                    return queries.resolve_lineage(
                        lineage.model_copy(update={"nodes": lineage.nodes[: index + 1]})
                    )
            raise PermissionError(
                "Search declaring owner is absent from current lineage"
            )

        def service_selection(
            current: ResolvedContext,
        ) -> SelectedServiceCredentials | None:
            target = request.service
            if target is None:
                return None
            return self._service_credentials_held(target, built(current), lineage)

        return await materialize_current_secrets(
            request,
            context_id=self.context_id,
            current_configuration=lambda: queries.resolve_lineage(lineage),
            binding_configuration=binding_configuration,
            instance_state=self.services.instance_state,
            inheritance_units=inheritance_units,
            authorize=authorize,
            backend=self.secret_backend,
            configured_service=service_selection,
        )

    async def publish_file_shown(self, fact: FileShowDetection, content: bytes) -> None:
        async with self.coordinator.hold():
            await self._validate_source()
        if sha256(content).hexdigest() != fact.sha256:
            raise ValueError("Shown content does not match its immutable digest")
        resource_id = await self.services.resources.register(
            idempotency_key=IdempotencyKey(
                f"file.show:{self.context_id}:{self.operation_id}:{fact.sha256}:{fact.page}"
            ),
            data=content,
            media_type=MediaType(fact.media_type),
            occurred_at=self.clock(),
        )
        stamped = FileShownFact(
            **fact.model_dump(),
            operation_id=self.operation_id,
            source_path=fact.path,
            resource_id=resource_id,
            resource_path=self.services.resources.materialize_path(resource_id),
        )
        async with self.coordinator.hold():
            await self._validate_source()
            command_id = self.command_id("file.shown")
            await self.submit(
                Command(
                    command_id=command_id,
                    name=SHOW_FILE_SHOWN,
                    data=PublishFileShown(
                        fact=stamped,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self.clock(),
                    ),
                )
            )

    async def publish_observation_shown(self, fact: ObservationShownFact) -> None:
        async with self.coordinator.hold():
            await self._validate_source()
            command_id = self.command_id("observation.shown")
            await self.submit(
                Command(
                    command_id=command_id,
                    name=SHOW_OBSERVATION,
                    data=PublishObservationShown(
                        fact=fact.model_copy(
                            update={"operation_id": self.operation_id}
                        ),
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self.clock(),
                    ),
                )
            )

    def _prepare_delegated_cancel(self, request: WorkRequest) -> PreparedEffectPort:
        """Ask the owner of a WorkItem this Agent delegated to stop it."""

        cancel = self.services.cancel_delegated
        if cancel is None or not isinstance(request, WorkCancelRequest):
            raise PermissionError("Work Handle receiver belongs to another Context")

        async def execute(
            target: WorkCancelRequest, _execution: StepKernelCtx
        ) -> JsonValue:
            return await cancel(target, self.operation_id)

        return PreparedEffect(provider_input=request, _execute=execute, requirements=())

    async def prepare_work(
        self, operation: WorkOperation, request: WorkRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Work canonical source proof",
        )
        async with self.coordinator.hold():
            await self.validate(operation.value, arguments)
            if (
                self.origin_run_id is None
                and operation is WorkOperation.CANCEL
                and request.context_id not in {None, self.context_id}
            ):
                return self._prepare_delegated_cancel(request)
            if self.origin_run_id is None and isinstance(request, WorkCreateRequest):
                for ref in request.initial_refs:
                    if await self.contexts.get_message(self.context_id, ref) is None:
                        raise PermissionError(
                            "WorkItem citation does not belong to this Context"
                        )
            prepared = await RunWorkOperations(self).prepare(operation, request, ctx)

        async def execute(
            _request: WorkRequest, execution: StepKernelCtx
        ) -> SyscallResult | JsonValue:
            async with self.coordinator.hold():
                await self._validate_source()
                await self._require_permissions_held(
                    prepared.requirements,
                    reason="Execute the exact prepared Context Work effect",
                    ownership=prepared.ownership,
                    disclosure=prepared.disclosure,
                )
                return await prepared.invoke(execution)

        return PreparedEffect(
            provider_input=request,
            _execute=execute,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            disclosure=prepared.disclosure,
            target_evidence=prepared.target_evidence,
        )

    async def operation(
        self, operation: OperationOperation, arguments: JsonObject
    ) -> JsonValue:
        async with self.coordinator.hold():
            state = await self.validate(operation.value, arguments)
            prepared = await self._prepare_operation_result_held(
                state, arguments, operation
            )
        return await self._read_operation_result(prepared)

    async def _prepare_operation_result_held(
        self, state: ContextState, arguments: JsonObject, operation: OperationOperation
    ) -> _PreparedOperationResult:
        self.coordinator.require_held()
        identity = arguments.get("operation_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("Operation result read requires an operation identity")
        owner_context_id = _optional_context_id(
            arguments.get("result_owner_context_id")
        )
        owner_run_id = _optional_run_id(arguments.get("result_owner_run_id"))
        source_operation_id = _optional_operation_id(
            arguments.get("result_source_operation_id")
        )
        if any(
            value is not None
            for value in (owner_context_id, owner_run_id, source_operation_id)
        ):
            raise ContextAccessDenied(
                "A Handle another Context returned has no readable result"
            )
        read = self._context_read_requirement()
        await self._require_permissions_held(
            (read,), ownership=(read,), reason="Read the actual Handle owner metadata"
        )
        prepared = _PreparedOperationResult(
            call_operation_id=self.operation_id,
            operation=operation,
            operation_id=OperationId(identity.strip()),
            owner_context_id=self.context_id,
            owner_run_id=None,
            settle_seconds=(
                0.0
                if operation is OperationOperation.STATE_READ
                else _settle_seconds(arguments)
            ),
        )
        record = await self._operation_result_target_held(state, prepared)
        return prepared.model_copy(update={"owner_run_id": record.run_id})

    @staticmethod
    def _operation_result_requirement(
        prepared: _PreparedOperationResult,
    ) -> PermissionRequirement:
        return PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=prepared.owner_context_id,
                resource_kind="operation",
                resource_identity=str(prepared.operation_id),
            ),
            level=PermissionLevel.READ,
        )

    async def _operation_result_target_held(
        self, state: ContextState, prepared: _PreparedOperationResult
    ) -> OperationRecord:
        self.coordinator.require_held()
        target_state = state
        if prepared.owner_context_id != self.context_id:
            raise ContextAccessDenied(
                "Foreign Handle has no recorded returned provenance"
            )
        record = target_state.operations.get(prepared.operation_id)
        if (
            record is None
            or record.context_id != prepared.owner_context_id
            or record.context_id != target_state.record.context_id
            or (
                prepared.owner_run_id is not None
                and record.run_id != prepared.owner_run_id
            )
        ):
            raise ContextAccessDenied(
                "Operation result is outside the exact returned Handle owner"
            )
        await self._require_result_handle_availability_held(state, target_state, record)
        return record

    async def _require_result_handle_availability_held(
        self,
        caller_state: ContextState,
        owner_state: ContextState,
        record: OperationRecord,
    ) -> HandleSpec:
        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None or (
            record.run_id is None
            and not isinstance(record.origin, CodeRunOperationOrigin)
        ):
            raise ContextAccessDenied("Handle result has no admitted owner runtime")
        configuration = await queries.configuration_for_held(owner_state, record.run_id)
        registry = queries.runtime_for(configuration).registry
        if not isinstance(record, NativeOperationRecord):
            raise ContextAccessDenied("Handle result has no native producer facts")
        source_id = record.host_handle_source_operation_id
        if source_id is not None:
            source = owner_state.operations.get(source_id)
            if (
                source is None
                or source.operation_id == record.operation_id
                or (source.context_id, source.run_id, source.origin)
                != (record.context_id, record.run_id, record.origin)
            ):
                raise ContextAccessDenied("Host Handle source differs from its owner")
            try:
                spec = registry.resolve_produced_handle_spec(str(source.request.name))
                arguments = record.request.arguments
                if isinstance(arguments, dict) and "identity" in arguments:
                    identity = _HANDLE_PUBLIC_IDENTITY.validate_python(
                        arguments["identity"]
                    )
                    if registry.resolve_native_handle_spec(identity.kind) != spec:
                        raise ContextAccessDenied(
                            "Host Handle identity differs from its declared producer"
                        )
            except (LookupError, ValueError) as error:
                raise ContextAccessDenied(
                    "Host Handle has no exact registered producer contract"
                ) from error
        else:
            raise ContextAccessDenied("Operation is not a Host-produced result Handle")
        reader = spec.result_reader()
        caller_configuration = await self._configuration_held(caller_state)
        role = caller_configuration.layer
        if reader is None or not all(
            condition.allows(role, caller=self.context_id, target=record.context_id)
            for condition in (spec.availability, reader.availability)
        ):
            raise ContextAccessDenied(
                "Handle result is not available to this caller and actual owner"
            )
        return spec

    async def _authorized_operation_result_held(
        self, prepared: _PreparedOperationResult
    ) -> tuple[ContextState, OperationRecord]:
        state = await self._validate_prepared_read_source(
            prepared.call_operation_id, prepared.operation.value
        )
        context_read = self._context_read_requirement()
        await self._require_permissions_held(
            (context_read,),
            ownership=(context_read,),
            reason="Read the actual Handle owner metadata",
        )
        record = await self._operation_result_target_held(state, prepared)
        read = self._operation_result_requirement(prepared)
        await self._require_permissions_held(
            (read,),
            ownership=(read,),
            reason="Read the exact owned or returned Handle operation result",
        )
        return state, record

    async def _read_operation_result(
        self, prepared: _PreparedOperationResult
    ) -> JsonValue:
        async with self.coordinator.hold():
            state, record = await self._authorized_operation_result_held(prepared)
            if prepared.operation is OperationOperation.STATE_READ:
                return operation_handle_state(
                    state.operations, record, observed_at=self.clock()
                ).model_dump(mode="json")
            if record.outcome is not None or prepared.settle_seconds == 0:
                return await self._project_settled_operation_result(prepared, record)
            # The settle window runs from the operation's dispatch, so Handles
            # read in one block share it instead of each waiting a full window.
            settle_seconds = prepared.settle_seconds
            if settle_seconds is not None:
                settle_seconds = max(
                    0.0, settle_seconds - (self.clock() - record.requested_at)
                )
        if settle_seconds == 0:
            async with self.coordinator.hold():
                _, record = await self._authorized_operation_result_held(prepared)
                return await self._project_settled_operation_result(prepared, record)
        subscription = self.contexts.subscribe(prepared.owner_context_id)
        try:
            if prepared.settle_seconds is None:
                await self._wait_for_operation(prepared, subscription)
            else:
                with anyio.move_on_after(settle_seconds):
                    await self._wait_for_operation(prepared, subscription)
        finally:
            with anyio.CancelScope(shield=True):
                await subscription.aclose()
        async with self.coordinator.hold():
            # Waiting freezes no grant: recheck provenance and current NONE
            # before projecting or copying the actual returned value bytes.
            _, record = await self._authorized_operation_result_held(prepared)
            return await self._project_settled_operation_result(prepared, record)

    async def _project_settled_operation_result(
        self, prepared: _PreparedOperationResult, record: OperationRecord
    ) -> JsonValue:
        del prepared
        return project_operation_result(record)

    async def _wait_for_operation(
        self,
        prepared: _PreparedOperationResult,
        subscription: ContextLogAdvanceSubscription,
    ) -> None:
        while True:
            async with self.coordinator.hold():
                _, record = await self._authorized_operation_result_held(prepared)
            if record.outcome is not None:
                return
            await subscription.receive()

    def _web_transfer_source_arguments(self, state: ContextState) -> JsonObject:
        source = self._source(state)
        arguments = resolve_json_value(
            source.request.arguments,
            repository=FilesystemPythonValueRepository(
                context_store_root(self.instance_root, self.context_id)
            ),
        )
        if not isinstance(arguments, dict):
            raise ContextAccessDenied(
                "Web transfer requires its actual source arguments"
            )
        return arguments

    def _web_transfer_ownership(
        self, admission: WebTransferAdmission, state: ContextState
    ) -> tuple[PermissionRequirement, ...]:
        arguments = self._web_transfer_source_arguments(state)
        url = arguments.get("url")
        if not isinstance(url, str):
            raise ContextAccessDenied("Web transfer ownership requires its actual URL")
        parts = urlsplit(url)
        destination = NetworkDestinationRequirement(
            host=parts.hostname or "",
            port=parts.port or (443 if parts.scheme == "https" else 80),
        )
        return (
            *self.services.filesystem_projection.ownership(
                LOCAL_INSTANCE_ID, resolve=Path.resolve
            ),
            *(
                (admission.endpoint,)
                if destination.names_task_network_environment
                else ()
            ),
            *owned_secret_requirements(
                web_transfer_requirements(admission),
                context_id=self.context_id,
            ),
        )

    async def prepare_web_transfer_admission(
        self,
        *,
        directory: PermissionRequirement,
        endpoint: PermissionRequirement,
        bindings: tuple[SecretBindingMetadata, ...],
        refusal_aliases: FilesystemRefusalAliases = (),
    ) -> WebTransferGrant:
        async with self.coordinator.hold():
            state = await self._validate_source()
            source = self._source(state)
            if source.request.name not in {
                SyscallName("web.download"),
                SyscallName("web.request_start"),
            }:
                raise ContextAccessDenied(
                    "Web transfer admission requires its actual download source"
                )
            if (
                source.phase is not OperationPhase.EXECUTING
                or state.record.lifecycle is not ContextLifecycle.OPEN
            ):
                raise PermissionUnavailableError(
                    (directory, endpoint),
                    reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                )
            arguments = self._web_transfer_source_arguments(state)
            if {str(binding.name) for binding in bindings} != set(
                referenced_secret_names(arguments)
            ):
                raise ContextAccessDenied(
                    "Web transfer bindings differ from its source secret references"
                )
            raw_url = arguments.get("url") if isinstance(arguments, dict) else None
            if not isinstance(raw_url, str):
                raise ContextAccessDenied("Web transfer source requires its exact URL")
            parts = urlsplit(raw_url)
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ContextAccessDenied(
                    "Web transfer source requires an HTTP endpoint"
                )
            expected = network_endpoint_requirement(
                NetworkDestinationRequirement(
                    host=parts.hostname,
                    port=parts.port or (443 if parts.scheme == "https" else 80),
                ),
                instance_id=LOCAL_INSTANCE_ID,
                namespace=NetworkNamespace.TASK,
                level=PermissionLevel.READ,
            ).object
            if endpoint.object != expected:
                raise ContextAccessDenied(
                    "Web transfer endpoint differs from its actual source URL"
                )
            admission = WebTransferAdmission(
                transfer_kind=WebTransferKind.DOWNLOAD
                if source.request.name == SyscallName("web.download")
                else WebTransferKind.REQUEST,
                source_operation_id=self.operation_id,
                context_id=self.context_id,
                run_id=self.origin_run_id,
                step_id=self.origin_step_id,
                code_run_claim_id=self.code_claim_id,
                goal_epoch=self._goal_epoch(state),
                directory=directory,
                endpoint=endpoint,
                bindings=bindings,
                refusal_aliases=refusal_aliases,
            )
            await self._require_permissions_held(
                web_transfer_requirements(admission),
                ownership=self._web_transfer_ownership(admission, state),
                reason="Admit this exact native Web transfer effect",
                refusal_aliases=admission.refusal_aliases,
            )
            # The endpoint was just resolved above, in this hold: grant it once
            # so the transfer's transport does not resolve it again.
            granted = grant_egress(
                admission.endpoint,
                revision=self.permission_revision(),
                lease=AdmissionLease(),
            )
            if isinstance(granted, Failure):
                raise ContextAccessDenied(granted.failure().sentence)
            return WebTransferGrant(admission, granted.unwrap())

    def web_transfer_operation(
        self, operation_id: OperationId, grant: WebTransferGrant
    ) -> WebTransferOperationPort:
        return WebTransferOperation(
            coordinator=self.coordinator,
            grant=grant,
            read_authority_held=partial(
                self._web_transfer_handle_held, operation_id, grant.admission
            ),
            permission_revision=self.permission_revision,
            write_revision=partial(self._web_transfer_write_revision, operation_id),
        )

    def _web_transfer_write_revision(self, operation_id: OperationId) -> object:
        queries = self.services.configurations
        if queries is None:
            return object()
        try:
            state = self.contexts.resident_state(self.context_id)
            record = state.operations.get(operation_id)
            return (
                queries.permission_revision(self.context_id),
                self._goal_epoch(state),
                state.record.lifecycle,
                None if record is None else record.phase,
            )
        except (ContextRuntimeUnavailableError, ValueError):
            return object()

    def _require_web_transfer_source(
        self, state: ContextState, admission: WebTransferAdmission
    ) -> None:
        source = self._source(state)
        if (
            admission.context_id != self.context_id
            or admission.run_id != self.origin_run_id
            or admission.step_id != self.origin_step_id
            or admission.code_run_claim_id != self.code_claim_id
            or admission.source_operation_id != self.operation_id
            or admission.goal_epoch != self._goal_epoch(state)
            or source.request.name
            != SyscallName(
                "web.download"
                if admission.transfer_kind is WebTransferKind.DOWNLOAD
                else "web.request_start"
            )
        ):
            raise ContextAccessDenied(
                "Web transfer admission differs from its actual source"
            )

    async def _web_transfer_handle_held(
        self, operation_id: OperationId, admission: WebTransferAdmission
    ) -> tuple[ContextLineage, tuple[PermissionRequirement, ...]]:
        self.coordinator.require_held()
        state = await self.contexts.snapshot(self.context_id)
        self._require_web_transfer_source(state, admission)
        record = state.operations.get(operation_id)
        if (
            not isinstance(record, NativeOperationRecord)
            or record.host_admission != admission
            or record.host_source_operation_id != self.operation_id
            or record.context_id != self.context_id
            or record.run_id != self.origin_run_id
            or record.origin != self.operation_origin
            or state.operations.origin_step_id(record) != self.origin_step_id
            or record.request.name
            != SyscallName(
                "web.download"
                if admission.transfer_kind is WebTransferKind.DOWNLOAD
                else "web.request"
            )
        ):
            raise ContextAccessDenied(
                "Web transfer requires its exact executing native Handle"
            )
        if (
            record.phase is not OperationPhase.EXECUTING
            or state.record.lifecycle is not ContextLifecycle.OPEN
        ):
            raise PermissionUnavailableError(
                web_transfer_requirements(admission),
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
            )
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("Web transfer requires current configuration")
        lineage = await queries.lineage_for_held(state)
        configuration = queries.resolve_lineage(lineage)
        try:
            for binding in admission.bindings:
                select_secret_materialization(
                    binding,
                    configuration=configuration,
                    instance=self.services.instance_state(),
                )
        except PermissionError:
            raise PermissionUnavailableError(
                web_transfer_requirements(admission),
                reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
            ) from None
        return lineage, self._web_transfer_ownership(admission, state)

    def code_author(self) -> str:
        state = self.snapshot()
        claim = calling_code(state, self._source(state))
        if claim is None:
            raise ContextAccessDenied("This operation was not made by code")
        name = (state.record.title or "").strip() or "Agent"
        return f"{name} ({state.record.context_id}), code {claim.code_run_id}"

    def permission_revision(self) -> object:
        queries = self.services.configurations
        if queries is None:
            return object()
        try:
            return queries.permission_revision(self.context_id)
        except (ContextRuntimeUnavailableError, ValueError):
            return object()

    async def submit_handle_operation(
        self, submission: HandleOperationSubmission
    ) -> None:
        if self.coordinator.held_by_current_task():
            await self._submit_handle_operation_held(submission)
            return
        async with self.coordinator.hold():
            await self._submit_handle_operation_held(submission)

    async def _submit_handle_operation_held(
        self, submission: HandleOperationSubmission
    ) -> None:
        self.coordinator.require_held()
        admission = submission.host_admission
        if admission is not None:
            state = await self._validate_source()
            self._require_web_transfer_source(state, admission)
            expected = (
                "web.download"
                if admission.transfer_kind is WebTransferKind.DOWNLOAD
                else "web.request"
            )
            if submission.operation != expected or not isinstance(
                submission.identity, (WebDownloadIdentity, WebRequestIdentity)
            ):
                raise ContextAccessDenied(
                    "Web transfer admission requires its actual Handle identity"
                )
            if (admission.transfer_kind is WebTransferKind.DOWNLOAD) != isinstance(
                submission.identity, WebDownloadIdentity
            ):
                raise ContextAccessDenied(
                    "Web transfer Handle differs from its admitted kind"
                )
            source = self._source(state)
            if source.phase is not OperationPhase.EXECUTING:
                raise PermissionUnavailableError(
                    web_transfer_requirements(admission),
                    reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                )
            if (
                self._web_transfer_source_arguments(state).get("url")
                != submission.identity.url
            ):
                raise ContextAccessDenied(
                    "Web transfer Handle differs from its source URL"
                )
            if isinstance(submission.identity, WebRequestIdentity):
                method = self._web_transfer_source_arguments(state).get("method", "GET")
                if (
                    not isinstance(method, str)
                    or method.upper() != submission.identity.method.upper()
                ):
                    raise ContextAccessDenied(
                        "Web request method differs from its actual source"
                    )
            await self._require_permissions_held(
                web_transfer_requirements(admission),
                ownership=self._web_transfer_ownership(admission, state),
                reason="Submit this exact native Web transfer effect",
                refusal_aliases=admission.refusal_aliases,
            )
        await self._submit_handle_held(submission, admission)

    async def _submit_handle_held(
        self,
        submission: HandleOperationSubmission,
        admission: NativeOperationAdmission | None = None,
    ) -> None:
        self.coordinator.require_held()
        state = await self.access.snapshot(self.caller)
        invoking = self._source(state)
        existing = state.operations.get(submission.operation_id)
        requested_at = self.clock() if existing is None else existing.requested_at
        request = record_handle_request(
            invoking, submission, admission=admission, requested_at=requested_at
        )
        if existing is not None:
            if (
                not isinstance(existing, NativeOperationRecord)
                or existing.context_id != request.context_id
                or existing.run_id != request.run_id
                or existing.origin != request.origin
                or existing.request != request.request
                or existing.deadline_at != request.deadline_at
                or existing.host_admission != request.host_admission
                or existing.host_handle_source_operation_id
                != request.host_handle_source_operation_id
                or existing.host_source_operation_id != request.host_source_operation_id
            ):
                raise ContextAccessDenied(
                    "Handle submission changed its recorded request"
                )
            if existing.phase is not OperationPhase.REQUEST_COMMITTED:
                return
        await self.submit(
            Command(
                command_id=handle_command_id(submission.operation_id, "request"),
                name=RECORD_SYSCALL_REQUEST,
                data=request,
            )
        )
        if not submission.defer_start:
            await self._record_handle_started_held(submission.operation_id)

    async def _record_handle_started_held(self, operation_id: OperationId) -> None:
        await self.submit(handle_started_command(operation_id, self.clock()))

    async def record_handle_operation_started(self, operation_id: OperationId) -> None:
        """Commit EXECUTING for a deferred Handle operation as its worker sends."""
        async with self.coordinator.hold():
            record = self.snapshot().operations.get(operation_id)
            if (
                record is None
                or record.context_id != self.context_id
                or record.run_id != self.origin_run_id
                or record.origin != self.operation_origin
            ):
                raise ContextAccessDenied(
                    "Handle start does not match its recorded owner"
                )
            if record.phase is not OperationPhase.REQUEST_COMMITTED:
                raise ContextAccessDenied(
                    "Handle start requires its operation to be unsent"
                )
            # The producing call has settled by the time its worker sends, so the
            # source-liveness check of `submit` cannot hold; the recorded owner
            # above is what authorizes the start, as for a Handle completion.
            await self.commands.submit_held(
                self.context_id,
                handle_started_command(operation_id, self.clock()),
                deadline=self.deadline_factory(),
            )

    async def submit_im_setup_lifecycle(
        self, submission: IMSetupLifecycleSubmission
    ) -> None:
        """Admit a host-owned IM setup lifetime before any provider work starts."""
        async with self.coordinator.hold():
            state = await self.access.snapshot(self.caller)
            source = self._source(state)
            source_arguments = source.request.arguments
            if not isinstance(source_arguments, dict):
                raise ContextAccessDenied("IM setup source arguments are not an object")
            if source.request.name not in {
                SyscallName("im.setup.begin"),
                SyscallName("im.setup.refresh"),
            }:
                raise ContextAccessDenied(
                    "IM setup lifecycle requires its exact begin or refresh call"
                )
            expected_tool_suffix = (
                ".setup.begin"
                if source.request.name == SyscallName("im.setup.begin")
                else ".setup.refresh"
            )
            if (
                source.request.tool_name is None
                or not source.request.tool_name.startswith("comms.")
                or not source.request.tool_name.endswith(expected_tool_suffix)
                or self.services.configurations is None
            ):
                raise ContextAccessDenied(
                    "IM setup lifecycle requires a native Context setup Tool"
                )

            platform_from_tool = source.request.tool_name.removeprefix("comms.")
            platform_from_tool = platform_from_tool.removesuffix(expected_tool_suffix)
            if platform_from_tool != submission.platform:
                raise ContextAccessDenied(
                    "IM setup lifecycle provider does not match its source Tool"
                )
            if source.request.name == SyscallName("im.setup.begin"):
                if source_arguments.get("scope") != "context":
                    raise ContextAccessDenied(
                        "IM setup lifecycle requires an own-Context setup.begin"
                    )
                recorded_name = source_arguments.get("name") or "main"
                if recorded_name != submission.name:
                    raise ContextAccessDenied(
                        "IM setup lifecycle profile does not match setup.begin"
                    )
            elif source_arguments.get("session_id") != submission.session_id:
                raise ContextAccessDenied(
                    "IM setup lifecycle session does not match setup.refresh"
                )

            configuration = await self.services.configurations.configuration_for_held(
                state
            )
            # A Step's setup keeps the configuration its Run started with; code
            # reads the Context's current one, which it was just checked under.
            source_configuration = (
                None
                if self.origin_run_id is None
                else await self._run_configuration(state, self.origin_run_id)
            )
            if source_configuration is not None and _permission_basis(
                configuration
            ) != _permission_basis(source_configuration):
                raise ContextAccessDenied(
                    "IM setup admission permissions changed during its source Run"
                )
            registry = self.services.configurations.runtime_for(configuration).registry
            tool_specs = tuple(
                spec
                for spec in registry.iter_tool_specs()
                if spec.qualified_name == source.request.tool_name
            )
            if len(tool_specs) != 1 or not tool_specs[0].owner:
                raise ContextAccessDenied(
                    "IM setup source Tool has no exact registered Plugin owner"
                )
            owner = tool_specs[0].owner
            provider_bindings = tuple(
                item.binding
                for item in configuration.plugins
                if item.binding is not None
                and PluginInstanceKey(
                    owner_kind=OwnerScopeKind.CONTEXT,
                    owner_id=item.origin.context_id,
                    name=item.name,
                    plugin_version=item.binding.version,
                ).registry_key
                == owner
            )
            if len(provider_bindings) != 1:
                raise ContextAccessDenied(
                    "IM setup source Plugin is not bound at its exact Context scope"
                )
            run_bindings = (
                provider_bindings
                if source_configuration is None
                else tuple(
                    item.binding
                    for item in source_configuration.plugins
                    if item.name == provider_bindings[0].name
                )
            )
            if len(run_bindings) != 1 or run_bindings[0] != provider_bindings[0]:
                raise ContextAccessDenied(
                    "IM setup provider binding differs from the source Run snapshot"
                )
            permission_basis: list[JsonValue] = [
                {
                    "origin": validate_json_value(
                        item.origin.model_dump(mode="json", include={"context_id"}),
                        location="im_setup.lifecycle.permission_basis.origin",
                    ),
                    "permissions": validate_json_value(
                        item.permissions.model_dump(mode="json"),
                        location="im_setup.lifecycle.permission_basis.permissions",
                    ),
                }
                for item in configuration.permission_scopes
            ]
            requirement = im_setup_permission(
                LOCAL_INSTANCE_ID,
                self.context_id,
                platform=submission.platform,
                name=submission.name,
                session_id=(
                    submission.session_id
                    if source.request.name == SyscallName("im.setup.refresh")
                    else None
                ),
            )
            lineage = await self.services.configurations.lineage_for_held(state)
            current = resolve_context_permissions(
                lineage,
                (requirement,),
                goal_epoch=lineage.nodes[-1].permission_goal_epoch,
                ownership=(requirement,),
            )
            if not current.permits_effect:
                raise PermissionError(
                    "Current object permissions refuse IM setup admission"
                )
            arguments: JsonObject = {
                "kind": "im_setup_lifecycle",
                "session_id": submission.session_id,
                "platform": submission.platform,
                "name": submission.name,
                "source_operation_id": str(self.operation_id),
                "provider_binding": provider_bindings[0].model_dump(mode="json"),
                "permission_basis": permission_basis,
                "permission_requirement": requirement.model_dump(mode="json"),
            }
            request = SyscallRequest(
                name=SyscallName("im.setup.lifecycle"),
                result_authority=source.request.result_authority,
                tool_name=source.request.tool_name,
                invocation_key=source.request.invocation_key,
                arguments=arguments,
            )
            existing = state.operations.get(submission.operation_id)
            requested_at = self.clock() if existing is None else existing.requested_at
            if existing is not None:
                if (
                    (existing.context_id, existing.run_id)
                    != (self.context_id, self.origin_run_id)
                    or existing.origin != self.operation_origin
                    or existing.request != request
                    or existing.deadline_at is not None
                    or not isinstance(existing, NativeOperationRecord)
                    or existing.host_handle_source_operation_id != self.operation_id
                ):
                    raise ContextAccessDenied(
                        "IM setup lifecycle changed its admitted request"
                    )
                if existing.phase is OperationPhase.EXECUTING:
                    return
                if existing.phase is OperationPhase.SETTLED:
                    raise ContextAccessDenied("IM setup lifecycle was already terminal")

            request_command_id = _im_setup_lifecycle_command_id(
                submission.operation_id, "request"
            )
            await self.submit(
                Command(
                    command_id=request_command_id,
                    name=RECORD_SYSCALL_REQUEST,
                    data=RecordSyscallRequest(
                        context_id=self.context_id,
                        run_id=self.origin_run_id,
                        operation_id=submission.operation_id,
                        origin=self.operation_origin,
                        request=request,
                        message_id=derive_message_id(request_command_id, 0),
                        occurred_at=requested_at,
                        deadline_at=None,
                        host_handle_source_operation_id=self.operation_id,
                    ),
                )
            )
            started_command_id = _im_setup_lifecycle_command_id(
                submission.operation_id, "execution-started"
            )
            await self.submit(
                Command(
                    command_id=started_command_id,
                    name=RECORD_SYSCALL_EXECUTION_STARTED,
                    data=RecordSyscallExecutionStarted(
                        operation_id=submission.operation_id,
                        message_id=derive_message_id(started_command_id, 0),
                        occurred_at=self.clock(),
                    ),
                )
            )

    async def im_setup_outlives_release(self) -> bool:
        state = await self.contexts.snapshot(self.context_id)
        return (
            self.origin_run_id is None
            and state.record.lifecycle is ContextLifecycle.OPEN
        )

    async def settle_im_setup_lifecycle(
        self,
        operation_id: OperationId,
        *,
        outcome: OperationOutcome,
        error: SyscallError,
    ) -> bool:
        """Settle setup through its canonical operation after source-Step exit."""
        if outcome is OperationOutcome.SUCCEEDED:
            raise ValueError("IM setup success must commit with its profile command")

        async with self.coordinator.hold():
            state = await self.contexts.snapshot(self.context_id)
            record = state.operations.get(operation_id)
            if record is None:
                raise ContextAccessDenied(
                    "IM setup lifecycle settlement does not match its exact operation"
                )
            record_arguments = record.request.arguments
            if not isinstance(record_arguments, dict):
                raise ContextAccessDenied(
                    "IM setup lifecycle settlement arguments are not an object"
                )
            if (
                (record.context_id, record.run_id)
                != (self.context_id, self.origin_run_id)
                or record.origin != self.operation_origin
                or record.request.name != SyscallName("im.setup.lifecycle")
                or record_arguments.get("kind") != "im_setup_lifecycle"
                or record_arguments.get("source_operation_id") != str(self.operation_id)
            ):
                raise ContextAccessDenied(
                    "IM setup lifecycle settlement does not match its exact operation"
                )

            # A setup code started outlives that code; only its Context ends it.
            owner_stopped = state.record.lifecycle is not ContextLifecycle.OPEN or (
                self.origin_run_id is not None
                and run_by_id(state, self.origin_run_id).phase
                not in {RunPhase.RUNNING, RunPhase.WAITING}
            )
            if outcome is OperationOutcome.CANCELLED or owner_stopped:
                outcome = OperationOutcome.CANCELLED
                error = SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("im_setup_lifecycle_cancelled"),
                    developer=DeveloperDiagnostic(
                        summary=(
                            "IM setup was cancelled because its owning Context or Run "
                            "stopped."
                        )
                    ),
                    agent_sentence=stated_text_sentence(
                        None,
                        "IM setup was cancelled because its owning Context or Run "
                        "stopped.",
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This call",
                    ),
                    details={},
                )

            command_name, command_data_type = {
                OperationOutcome.FAILED: (RECORD_SYSCALL_FAILURE, RecordSyscallFailure),
                OperationOutcome.TIMED_OUT: (
                    RECORD_SYSCALL_TIMED_OUT,
                    RecordSyscallTimedOut,
                ),
                OperationOutcome.CANCELLED: (
                    RECORD_SYSCALL_CANCELLED,
                    RecordSyscallCancelled,
                ),
                OperationOutcome.OUTCOME_UNKNOWN: (
                    RECORD_SYSCALL_OUTCOME_UNKNOWN,
                    RecordSyscallOutcomeUnknown,
                ),
            }[outcome]
            if record.phase is OperationPhase.SETTLED:
                if record.outcome is OperationOutcome.SUCCEEDED:
                    return False
                if record.outcome is outcome and record.error == error:
                    return False
                raise ContextAccessDenied(
                    "IM setup lifecycle already has a different terminal outcome"
                )
            command_id = _im_setup_lifecycle_command_id(operation_id, outcome.value)
            await self.commands.submit_held(
                self.context_id,
                Command(
                    command_id=command_id,
                    name=command_name,
                    data=command_data_type(
                        operation_id=operation_id,
                        error=error,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self.clock(),
                    ),
                ),
                deadline=self.deadline_factory(),
            )
            return True

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        async with self.coordinator.hold():
            record = self.snapshot().operations.get(completion.operation_id)
            if (
                record is None
                or record.context_id != self.context_id
                or record.run_id != self.origin_run_id
                or record.origin != self.operation_origin
                or record.request.name != completion.operation
                or handle_public_identity(record) != completion.identity
            ):
                raise ContextAccessDenied(
                    "Handle completion does not match its recorded owner and request"
                )
            await self.commands.submit_held(
                self.context_id,
                handle_completion_command(
                    completion,
                    context_id=self.context_id,
                    owner_run_id=self.origin_run_id,
                    command_id=handle_command_id(
                        completion.operation_id, completion.status.value
                    ),
                    occurred_at=record.terminal_at
                    if record.terminal_at is not None
                    else self.clock(),
                ),
                deadline=self.deadline_factory(),
            )

    async def complete_context_handle_operation(
        self, completion: HandleCompletion
    ) -> None:
        async with self.coordinator.hold():
            await self._validate_source()
            record = self.snapshot().operations.get(completion.operation_id)
            if (
                record is None
                or record.context_id != self.context_id
                or record.request.name != completion.operation
                or handle_public_identity(record) != completion.identity
            ):
                raise ContextAccessDenied(
                    "Handle completion does not match its recorded Context and request"
                )
            # A CodeRun's operation records no Run; its terminal wakes the
            # Agent through the call end, so it needs no readiness message.
            owner_run_id = record.run_id
            if record.outcome is not None:
                return
            await self.commands.submit_held(
                self.context_id,
                handle_completion_command(
                    completion,
                    context_id=self.context_id,
                    owner_run_id=owner_run_id,
                    command_id=handle_command_id(
                        completion.operation_id, completion.status.value
                    ),
                    occurred_at=self.clock(),
                ),
                deadline=self.deadline_factory(),
            )

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        state = self.contexts.resident_state(self.context_id)
        record = state.operations.get(operation_id)
        return (
            record.public_record()
            if isinstance(record, NativeOperationRecord)
            and record.context_id == self.context_id
            else None
        )

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        state = self.contexts.resident_state(self.context_id)
        return tuple(
            record.public_record()
            for record in state.operations.operations
            if isinstance(record, NativeOperationRecord)
            and record.context_id == self.context_id
        )

    def resolve_frozen_execution_registrar(
        self, source_run_id: RunId, operation_name: str
    ) -> PluginKernelOpRegistrar | None:
        """The registrar the source Run's frozen chain already acquired.

        A missing Run, view, or acquired registrar is unidentified. This read
        does not construct a provider.
        """

        configurations = self.services.configurations
        if configurations is None:
            return None
        source = next(
            (
                run
                for run in legacy_runs.retained_runs(self.snapshot())
                if run.invocation.run_id == source_run_id
            ),
            None,
        )
        # A configuration nobody has read has no view either.
        if source is None or isinstance(source.configuration, UnreadRunConfiguration):
            return None
        view = configurations.materialized_runtime(source.configuration)
        if view is None:
            return None
        return _acquired_execution_registrar(
            view.driver_registry,
            operation_name,
            contribution_owner_chain(
                context_lineage=tuple(
                    revision.context_id for revision in source.configuration.lineage
                )
            ),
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

        configurations = self.services.configurations
        if configurations is None:
            return ()
        chain = contribution_owner_chain(
            context_lineage=tuple(
                revision.context_id
                for revision in configurations.resident_configuration(
                    self.context_id
                ).lineage
            )
        )
        acquired: list[PluginKernelOpRegistrar] = []
        for view in configurations.materialized_runtimes(self.context_id):
            registrar = _acquired_execution_registrar(
                view.driver_registry, operation_name, chain
            )
            if registrar is not None and all(
                registrar is not seen for seen in acquired
            ):
                acquired.append(registrar)
        return tuple(acquired)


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


def _im_setup_lifecycle_command_id(
    operation_id: OperationId, transition: str
) -> CommandId:
    return CommandId(f"im-setup-lifecycle:{operation_id}:{transition}")


def _permission_basis(configuration: ResolvedContext) -> list[dict[str, object]]:
    return [
        {
            "origin": item.origin.model_dump(mode="json", include={"context_id"}),
            "permissions": item.permissions.model_dump(mode="json"),
        }
        for item in configuration.permission_scopes
    ]


def _optional_context_id(value: JsonValue) -> ContextId | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ContextAccessDenied("Returned Handle Context identity is invalid")
    return ContextId(value.strip())


def _optional_run_id(value: JsonValue) -> RunId | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ContextAccessDenied("Returned Handle Run identity is invalid")
    return RunId(value.strip())


def _optional_operation_id(value: JsonValue) -> OperationId | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ContextAccessDenied("Returned Handle source operation is invalid")
    return OperationId(value.strip())


def _settle_seconds(arguments: JsonObject) -> float | None:
    if "settle_seconds" not in arguments:
        return 0.0
    value = arguments["settle_seconds"]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    if not isfinite(value):
        raise ValueError("Operation settle_seconds must be finite")
    return max(0.0, float(value))
