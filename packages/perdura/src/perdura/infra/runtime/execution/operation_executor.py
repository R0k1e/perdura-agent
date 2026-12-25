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
    SentMessageDelivery,
)
from perdura.abi.plugin.configuration import PluginConfigInheritanceUnit
from perdura.abi.plugin.email import EmailOutboundIntent, EmailOutboundQueuedReceipt
from perdura.abi.plugin.endpoint import context_endpoint_id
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
    HandleCompletionWithError,
    HandleOperationSubmission,
    HandlePublicIdentity,
    IMActivationDelivery,
    WebDownloadIdentity,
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
from perdura.app.context_runtime_queries import (
    ContextQuestions,
    ContextRuntimeQueries,
)
from perdura.app.plugin_agent_use_cases import PluginAgentUseCasesPort
from perdura.app.prepared_communication_targets import (
    RequesterApprovalTargets,
    StepChannelTargetAuthority,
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
from perdura.infra.runtime.context_execution_access import (
    only_notes,
    require_recorded_call,
)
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
from perdura.infra.runtime.sandbox.send_places import bound_send_place
from perdura.kernel.communication.channel_rows import channel_owner, is_member
from perdura.kernel.communication.interaction_commands import (
    ADMIT_PERMISSION_APPROVAL,
    AdmitPermissionApproval,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.call_source import require_live_call
from perdura.kernel.context.code_run_definitions import CodeRunSubmitted
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunRecord
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.operation_source import CodeRunOperationSource
from perdura.kernel.context.permissions import (
    resolve_context_permissions,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import (
    BuiltContext,
    ContextLineage,
    ResolvedContext,
)
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    MESSAGE,
    OPERATION,
    context_of,
    context_record,
)
from perdura.kernel.context.work.publications import PublicationFile
from perdura.kernel.execution.file_shown_messages import (
    SHOW_FILE_SHOWN,
    PublishFileShown,
)
from perdura.kernel.execution.observation_shown_messages import (
    SHOW_OBSERVATION,
    PublishObservationShown,
)
from perdura.kernel.inbox.claims import calling_code
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID, InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.handle_identity import handle_public_identity
from perdura.kernel.operation.handle_state import operation_handle_state
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    project_operation_result,
)
from perdura.kernel.operation.result_read import operation_result_was_read
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
    handle_command_id,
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


class RunOperationContexts(ContextExecutionReceipts, ContextQuestions, Protocol):
    def read_at_once[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """The same as `read`, for a caller that cannot wait."""
        ...

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription: ...


class RunOperationAdmission(Protocol):
    async def now(self, caller: ContextCaller) -> ContextNow: ...
    async def preparation_state(self, caller: ContextCaller) -> ContextNow: ...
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
    async def materialize_path(self, resource_id: ResourceId) -> str: ...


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
    instance_state: Callable[[], InstanceRows]
    settings: SettingsUseCases
    public_base_url: str
    endpoint_limit: int
    deliveries_per_minute: int
    sandbox_profile: SandboxProfile
    configurations: ContextRuntimeQueries | None = None
    cancel_handle_work: Callable[[OperationId], Awaitable[bool]] | None = None
    cancel_delegated: (
        Callable[[WorkCancelRequest, OperationId], Awaitable[JsonObject]] | None
    ) = None


class _PreparedCanonicalCode(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_operation_id: OperationId
    code_run_id: CodeRunId
    defined_at: MessageId | None = None


class _PreparedOperationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    call_operation_id: OperationId
    operation: OperationOperation
    operation_id: OperationId
    owner_context_id: ContextId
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
    """The Host operations of one recorded call of code."""

    contexts: RunOperationContexts
    access: RunOperationAdmission
    commands: RunOperationCommands
    coordinator: ContextAdmissionCoordinator
    context_id: ContextId
    operation_id: OperationId
    operation_origin: CodeRunOperationOrigin
    instance_root: Path
    clock: Callable[[], OccurredAt]
    deadline_factory: Callable[[], LocalDeadline]
    user_timezone: str | None
    secret_backend: SecretOperationPort
    services: RunOperationServices
    sources: CallSources | None = None
    _posted_message_ids: list[MessageId] = field(default_factory=list, init=False)
    _committed: list[CommandId] = field(default_factory=list, init=False)

    def for_operation(self, operation_id: str) -> "RunOwnedOperationExecutor":
        """These operations, acting for the ongoing Operation this call started."""

        return replace(self, operation_id=OperationId(operation_id))

    @property
    def code_claim_id(self) -> MessageId:
        return self.operation_origin.claim_message_id

    @property
    def source_versions(self) -> tuple[SourceRead, ...]:
        return () if self.sources is None else self.sources.versions

    async def _configuration_held(self, state: ContextNow) -> BuiltContext:
        """The configuration code reads now."""

        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None:
            raise RuntimeError("A CodeRun's call requires current configuration")
        return await queries.configuration_for_held(state)

    @property
    def caller(self) -> ContextCaller:
        return ContextCaller(
            context_id=self.context_id,
            run_id=None,
            operation_id=self.operation_id,
        )

    @property
    def committed_message_ids(self) -> tuple[MessageId, ...]:
        return tuple(dict.fromkeys(self._posted_message_ids))

    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """Ask the rows of the Context this call belongs to."""

        return await self.contexts.read(self.context_id, question)

    def read_at_once[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return self.contexts.read_at_once(self.context_id, question)

    def tool_call_operations(self, invocation_key: str) -> tuple[OperationRecord, ...]:
        def made(rows: ContextRows) -> tuple[OperationRecord, ...]:
            self._source(rows)
            return tuple(
                item
                for item in rows.where(OPERATION, "claim", str(self.code_claim_id))
                if item.request.invocation_key == invocation_key
            )

        return self.read_at_once(made)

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
        source = await self.read(self._source)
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

    async def _admitted_preparation(self) -> ContextNow:
        """Read this operation before or after the effect barrier.

        Matching the recorded request is preparation, not a provider command.
        Provider commands keep ``access.now`` and still require
        ``EXECUTING``. Preparation uses its own typed admission port.
        """

        return await self.access.preparation_state(self.caller)

    async def validate(self, name: str, arguments: JsonObject) -> ContextNow:
        self.coordinator.require_held()
        state = await self._admitted_preparation()
        operation = await self.read(self._source)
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

    def _source(self, rows: RowReader) -> NativeOperationRecord:
        operation = rows.get(OPERATION, str(self.operation_id))
        if (
            operation is None
            or operation.context_id != self.context_id
            or operation.run_id is not None
            or operation.origin != self.operation_origin
        ):
            raise ContextAccessDenied("Operation does not match its admitted origin")
        return operation

    def _goal_epoch(self, rows: RowReader) -> int:
        """The goal this call was admitted under."""

        authorization = self._source(rows).authorization
        return (
            context_of(rows).permission_goal_epoch
            if authorization is None
            else authorization.goal_epoch
        )

    async def submit(self, command: Command) -> AppendReceipt:
        self.coordinator.require_held()
        if command.name != ADMIT_PERMISSION_APPROVAL and not only_notes(command):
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
        configuration = await configurations.prepared_resident(self.context_id)
        return configurations.runtime_for(
            configuration
        ).registry.resolve_syscall_secret_parameters(name)

    async def secret_replacements(
        self,
        arguments: JsonObject,
    ) -> tuple[tuple[str, str], ...]:
        source = self.read_at_once(self._source)
        return secret_argument_replacements(
            arguments,
            await self._secret_parameters(str(source.request.name)),
        )

    async def run(self, operation: RunOperation, arguments: JsonObject) -> JsonValue:
        async with self.coordinator.hold():
            await self.validate(operation.value, arguments)
            prepared = await self._prepare_canonical_code_held(arguments)
        return await self._read_canonical_code(prepared)

    def _context_read_requirement(self) -> PermissionRequirement:
        return PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=self.context_id
            ),
            level=PermissionLevel.READ,
        )

    async def _prepare_canonical_code_held(
        self, arguments: JsonObject
    ) -> _PreparedCanonicalCode:
        self.coordinator.require_held()
        # The field names the claim of the code that is asked for.
        identity = arguments.get("step_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("run.canonical_code requires a Step identity")
        created = arguments.get("created_step_id")
        if created is not None and (
            not isinstance(created, str) or not created.strip()
        ):
            raise ValueError("run.canonical_code requires a valid defining identity")
        read = self._context_read_requirement()
        await self._require_permissions_held(
            (read,), ownership=(read,), reason="Read the actual Context code metadata"
        )
        record = await self.read(partial(_code_run_named, identity=identity.strip()))
        if record is None:
            raise ValueError("run.canonical_code: this Context ran no such code")
        return _PreparedCanonicalCode(
            call_operation_id=self.operation_id,
            code_run_id=record.code_run_id,
            defined_at=None if created is None else MessageId(created.strip()),
        )

    async def _read_canonical_code(self, prepared: _PreparedCanonicalCode) -> JsonValue:
        async with self.coordinator.hold():
            await self._validate_prepared_read_source(
                prepared.call_operation_id, RunOperation.CANONICAL_CODE.value
            )
            read = self._context_read_requirement()
            await self._require_permissions_held(
                (read,), ownership=(read,), reason="Read the prepared Context code"
            )
            record, archived, defining = await self.read(
                lambda rows: (
                    rows.get(CODE_RUN_RECORD, str(prepared.code_run_id)),
                    rows.get(CODE_RUN_ARCHIVE, str(prepared.code_run_id)),
                    None
                    if prepared.defined_at is None
                    else _code_run_named(rows, identity=str(prepared.defined_at)),
                )
            )
            if record is None:
                raise ContextAccessDenied("The prepared source is absent")
            if prepared.defined_at is not None and defining is None:
                raise ContextAccessDenied("The defining source is absent")
            if archived is None:
                submitted = await self.contexts.get_message(
                    self.context_id, record.submitted_message_id
                )
                payload = None if submitted is None else submitted[2].data
                if (
                    not isinstance(payload, CodeRunSubmitted)
                    or payload.code_run_id != record.code_run_id
                ):
                    raise ContextAccessDenied("The submission of this code is absent")
                code = payload.canonical_code
            else:
                code = archived.code
            return {
                "code_run_id": str(record.code_run_id),
                "title": record.title,
                "canonical_code": code,
                **(
                    {}
                    if defining is None
                    else {
                        "defined_at": {
                            "code_run_id": str(defining.code_run_id),
                            "title": defining.title,
                        }
                    }
                ),
            }

    async def _validate_prepared_read_source(
        self, operation_id: OperationId, name: str
    ) -> ContextNow:
        self.coordinator.require_held()
        state = await self._validate_source()
        source = await self.read(self._source)
        if operation_id != self.operation_id or str(source.request.name) != name:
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
            or ctx.run_id is not None
            or ctx.operation_id != self.operation_id
            or ctx.step_id is not None
            or ctx.instance_id != LOCAL_INSTANCE_ID
        ):
            raise ContextAccessDenied("Operation preparation has another caller")
        async with self.coordinator.hold():
            state = await self.validate(operation.value, arguments)
            if operation is RunOperation.CANONICAL_CODE:
                code = await self._prepare_canonical_code_held(arguments)
                read = self._context_read_requirement()

                async def read_code(
                    prepared: _PreparedCanonicalCode, _execution: StepKernelCtx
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

    async def _validate_source(self) -> ContextNow:
        # Preparation and the permission check run before the effect barrier,
        # while the operation is still REQUEST_COMMITTED.
        state = await self._admitted_preparation()
        source = await self.read(self._source)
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
        self, *, goal_epoch: int | None = None
    ) -> RunCommunicationOperations:
        return RunCommunicationOperations(
            self,
            self.services.filesystem_projection,
            self.services.im_admission,
            self._call_source(goal_epoch),
        )

    def _call_source(self, goal_epoch: int | None) -> CodeRunOperationSource:
        return CodeRunOperationSource(
            context_id=self.context_id,
            claim_message_id=self.code_claim_id,
            operation_id=self.operation_id,
            goal_epoch=self.read_at_once(self._goal_epoch)
            if goal_epoch is None
            else goal_epoch,
        )

    def _interactions(
        self, *, goal_epoch: int | None = None
    ) -> RunInteractionOperations:
        return RunInteractionOperations(
            self,
            self._call_source(goal_epoch),
            self._communication(goal_epoch=goal_epoch),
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

    async def prepare_channel(
        self,
        operation: ChannelOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
    ) -> PreparedEffectPort:
        async def admit() -> tuple[ContextId | None, ContextId | None]:
            await self.validate(operation.value, arguments)
            if operation is not ChannelOperation.SEND:
                return None, None
            intent = ChannelSendIntent.model_validate(arguments)
            member, owner = await self.read(
                lambda rows: (
                    is_member(
                        rows, intent.channel_id, context_endpoint_id(self.context_id)
                    ),
                    channel_owner(rows, intent.channel_id),
                )
            )
            if not member:
                raise ContextAccessDenied(
                    "Context sender is not a member of its Channel"
                )
            # A reply on a Channel another Context owns is a message to it.
            if owner == self.context_id:
                return None, None
            return owner, owner

        async def prepare_held(
            owner: ContextId | None, _restored: ContextNow | None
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
            _admitted: None, _restored: ContextNow | None
        ) -> JsonObject | None:
            await self._validate_source()
            await self._require_permissions_held(
                prepared.requirements,
                reason="Execute the exact prepared Channel effect",
                ownership=prepared.ownership,
            )
            await self._communication().require_delivery_accounts(ctx, prepared.targets)
            if self.sources is not None:
                await self.sources.confirm_held()
            return await self.services.context_messages.send_channel(
                self.caller,
                prepared.intent,
                expected_owner=prepared.target_context_id,
                delivery_targets=prepared.targets,
                expected_members=prepared.members,
                publications=self.services.submission_files,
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
        activation_id: OperationId | None = None,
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
                activation_id=activation_id,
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
        return context_secret_revisions(self.contexts.now_at_once(self.context_id))

    async def accepted_channel_send_result(
        self, arguments: JsonObject
    ) -> JsonObject | None:
        source = await self.read(self._source)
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
        self.read_at_once(self._source)
        return self._communication().im_session_binding(
            platform=platform, name=name, chat_id=chat_id
        )

    def im_session_of_channel(self, channel_id: str) -> str | None:
        self.read_at_once(self._source)
        return self._communication().im_session_of_channel(channel_id)

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        self.read_at_once(self._source)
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
        activation_id: OperationId | None = None,
    ) -> SentMessageDelivery:
        async with self.coordinator.hold():
            await self._validate_source()
            return await self._communication().post_owned_message(
                channel_id=channel_id,
                identity=identity,
                text=text,
                account=account,
                activation_id=activation_id,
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
                        if not await interactions.is_open(query.query):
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

    def _require_live_source(self, rows: RowReader) -> None:
        require_live_call(
            rows,
            self._source(rows),
            goal_epoch=self._goal_epoch(rows),
            require_interactive=False,
        )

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
            validate_source=self._require_live_source,
            standing=self._standing_grants,
            code_end=await self._end_of_waiting_code(),
            note=self._note_pre_effect_authorization,
            attempt=attempt_or_wait,
        )

    async def _end_of_waiting_code(self) -> anyio.Event | None:
        """The end of the code that waits for this call, if any waits.

        No code waits for a call that already gave its Handle: its work goes on
        after that code, and so does what the work asks a person.
        """

        code_end = bound_code_end(self.operation_id)
        if code_end is None or await self.read(
            lambda rows: self._source(rows).returned_handle
        ):
            return None
        return code_end

    async def _wait_for_open_card(self) -> None:
        """Wait on the card this call of code already asked, if it is unanswered.

        A preparation posts the card under its own hold and waits in a later
        attempt. Its code may be cancelled or end between the two, or during
        that attempt, and may then ask nothing: evaluating the permissions
        again would fail a call that only waits. The wait itself decides what
        becomes of a call whose code is gone. A call continued after its code
        ended waits for nothing and is evaluated.
        """

        if await self._end_of_waiting_code() is None:
            return
        asked = await self.read(self._open_card)
        if not asked:
            return
        raise PermissionRequiredError(
            requirements=tuple(requirement for requirement, _ in asked),
            request_message_ids=tuple(message_id for _, message_id in asked),
        )

    def _open_card(
        self, rows: RowReader
    ) -> tuple[tuple[PermissionRequirement, MessageId], ...]:
        operation = self._source(rows)
        authorization = operation.authorization
        if (
            authorization is None
            or approval_verdict(rows, operation) is not AuthorizationVerdict.PENDING
        ):
            return ()
        return tuple(
            (requirement, message_id)
            for message_id in authorization.request_message_ids
            if (card := rows.get(MESSAGE, str(message_id))) is not None
            and isinstance(card.content, InteractionRequestContent)
            and isinstance(card.content.request, ApprovalRequest)
            for requirement in requested_requirements(card.content.request.permissions)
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
        if (await self.read(self._source)).authorization is not None:
            await complete_recorded_ancestor_reviews(
                contexts=self.contexts,
                context_id=self.context_id,
                operation_id=self.operation_id,
                now=self.contexts.now,
                read_receipt=self.contexts.read_command_receipt,
                get_message=self.contexts.get_message,
                submit=lambda writer_id, command: self.commands.submit_held(
                    writer_id, command, deadline=self.deadline_factory()
                ),
                occurred_at=self.clock(),
            )
        interactions = self._interactions(goal_epoch=state.record.permission_goal_epoch)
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

        if (
            state is OperationAuthorizationState.AWAITING
            and (place := bound_send_place()) is not None
        ):
            # Nobody knows when a person answers: later sends go ahead.
            place.give_up()

        if not message_ids:
            return
        operation, current_epoch = await self.read(
            lambda rows: (
                rows.get(OPERATION, str(self.operation_id)),
                context_of(rows).permission_goal_epoch,
            )
        )
        if operation is None:
            return
        target = authorization_note_target(
            operation,
            state=state,
            request_message_ids=message_ids,
            goal_epoch=current_epoch,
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
        model_id = configuration.settings.default_model_id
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
            source, held = await self.read(
                lambda rows: (
                    self._source(rows),
                    rows.get(OPERATION, str(submission.operation_id)),
                )
            )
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
            if held is not None:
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
        state, record = await self.read(
            lambda rows: (context_now(rows), rows.get(OPERATION, str(operation_id)))
        )
        if (
            record is None
            or not isinstance(
                record.host_admission, (ConfiguredSearchAdmission, ModelSearchAdmission)
            )
            or record.host_source_operation_id != self.operation_id
            or not self._made(record)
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
                current_lineage = await queries.lineage_for_held(
                    await self.contexts.now(self.context_id)
                )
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
        configuration = await configurations.prepared_resident(self.context_id)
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
            else await self.contexts.now(self.context_id)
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
            resource_path=await self.services.resources.materialize_path(resource_id),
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
            if operation is WorkOperation.CANCEL and request.context_id not in {
                None,
                self.context_id,
            }:
                return self._prepare_delegated_cancel(request)
            if isinstance(request, WorkCreateRequest):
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
        self, state: ContextNow, arguments: JsonObject, operation: OperationOperation
    ) -> _PreparedOperationResult:
        self.coordinator.require_held()
        identity = arguments.get("operation_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("Operation result read requires an operation identity")
        if any(
            arguments.get(field) is not None
            for field in (
                "result_owner_context_id",
                "result_owner_run_id",
                "result_source_operation_id",
            )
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
            settle_seconds=(
                0.0
                if operation is OperationOperation.STATE_READ
                else _settle_seconds(arguments)
            ),
        )
        await self._operation_result_target_held(state, prepared)
        return prepared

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
        self, state: ContextNow, prepared: _PreparedOperationResult
    ) -> NativeOperationRecord:
        self.coordinator.require_held()
        if prepared.owner_context_id != self.context_id:
            raise ContextAccessDenied(
                "Foreign Handle has no recorded returned provenance"
            )
        record, source = await self.read(
            partial(_handle_and_source, operation_id=prepared.operation_id)
        )
        if record is None or record.context_id != self.context_id:
            raise ContextAccessDenied(
                "Operation result is outside the exact returned Handle owner"
            )
        await self._require_result_handle_availability_held(state, record, source)
        return record

    async def _require_result_handle_availability_held(
        self,
        state: ContextNow,
        record: NativeOperationRecord,
        source: NativeOperationRecord | None,
    ) -> HandleSpec:
        """Refuse a result whose producer or reader is not this Agent's.

        `source` is the call that returned the Handle, None when it is none.
        """

        self.coordinator.require_held()
        queries = self.services.configurations
        if queries is None or not isinstance(record.origin, CodeRunOperationOrigin):
            raise ContextAccessDenied("Handle result has no admitted owner runtime")
        configuration = await queries.configuration_for_held(state)
        registry = queries.runtime_for(configuration).registry
        if source is None or (source.context_id, source.origin) != (
            record.context_id,
            record.origin,
        ):
            raise ContextAccessDenied("Operation is not a Host-produced result Handle")
        try:
            spec = registry.resolve_produced_handle_spec(str(source.request.name))
            arguments = record.request.arguments
            if (
                source is not record
                and isinstance(arguments, dict)
                and "identity" in arguments
            ):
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
        reader = spec.result_reader()
        if reader is None or not all(
            condition.allows(
                configuration.layer, caller=self.context_id, target=record.context_id
            )
            for condition in (spec.availability, reader.availability)
        ):
            raise ContextAccessDenied(
                "Handle result is not available to this caller and actual owner"
            )
        return spec

    async def _authorized_operation_result_held(
        self, prepared: _PreparedOperationResult
    ) -> NativeOperationRecord:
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
        return record

    async def _read_operation_result(
        self, prepared: _PreparedOperationResult
    ) -> JsonValue:
        async with self.coordinator.hold():
            record = await self._authorized_operation_result_held(prepared)
            if prepared.operation is OperationOperation.STATE_READ:
                read = await self.read(
                    lambda rows: operation_result_was_read(
                        rows, str(record.operation_id)
                    )
                )
                return operation_handle_state(
                    record, read=read, observed_at=self.clock()
                ).model_dump(mode="json")
            if record.outcome is not None or prepared.settle_seconds == 0:
                return project_operation_result(record)
            # The settle window runs from the operation's dispatch, so Handles
            # read in one block share it instead of each waiting a full window.
            settle_seconds = prepared.settle_seconds
            if settle_seconds is not None:
                settle_seconds = max(
                    0.0, settle_seconds - (self.clock() - record.requested_at)
                )
        if settle_seconds == 0:
            async with self.coordinator.hold():
                record = await self._authorized_operation_result_held(prepared)
                return project_operation_result(record)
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
            record = await self._authorized_operation_result_held(prepared)
            return project_operation_result(record)

    async def _wait_for_operation(
        self,
        prepared: _PreparedOperationResult,
        subscription: ContextLogAdvanceSubscription,
    ) -> None:
        while True:
            async with self.coordinator.hold():
                record = await self._authorized_operation_result_held(prepared)
            if record.outcome is not None:
                return
            await subscription.receive()

    def _web_transfer_source_arguments(
        self, source: NativeOperationRecord
    ) -> JsonObject:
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
        self, admission: WebTransferAdmission, source: NativeOperationRecord
    ) -> tuple[PermissionRequirement, ...]:
        arguments = self._web_transfer_source_arguments(source)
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
            source, goal_epoch = await self.read(
                lambda rows: (self._source(rows), self._goal_epoch(rows))
            )
            if source.request.name not in {
                SyscallName("web.download"),
                SyscallName("web.request"),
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
            arguments = self._web_transfer_source_arguments(source)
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
                run_id=None,
                step_id=None,
                code_run_claim_id=self.code_claim_id,
                goal_epoch=goal_epoch,
                directory=directory,
                endpoint=endpoint,
                bindings=bindings,
                refusal_aliases=refusal_aliases,
            )
            await self._require_permissions_held(
                web_transfer_requirements(admission),
                ownership=self._web_transfer_ownership(admission, source),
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
            return (
                queries.permission_revision(self.context_id),
                *self.read_at_once(
                    lambda rows: (
                        self._goal_epoch(rows),
                        context_of(rows).lifecycle,
                        None
                        if (record := rows.get(OPERATION, str(operation_id))) is None
                        else record.phase,
                    )
                ),
            )
        except (ContextRuntimeUnavailableError, ValueError):
            return object()

    def _require_web_transfer_source(
        self, rows: RowReader, admission: WebTransferAdmission
    ) -> NativeOperationRecord:
        source = self._source(rows)
        if (
            admission.context_id != self.context_id
            or admission.code_run_claim_id != self.code_claim_id
            or admission.source_operation_id != self.operation_id
            or admission.goal_epoch != self._goal_epoch(rows)
            or source.request.name
            != SyscallName(
                "web.download"
                if admission.transfer_kind is WebTransferKind.DOWNLOAD
                else "web.request"
            )
        ):
            raise ContextAccessDenied(
                "Web transfer admission differs from its actual source"
            )
        return source

    async def _web_transfer_handle_held(
        self, operation_id: OperationId, admission: WebTransferAdmission
    ) -> tuple[ContextLineage, tuple[PermissionRequirement, ...]]:
        self.coordinator.require_held()
        state, source, record = await self.read(
            lambda rows: (
                context_now(rows),
                self._require_web_transfer_source(rows, admission),
                rows.get(OPERATION, str(operation_id)),
            )
        )
        if (
            record is None
            or (
                record.operation_id != self.operation_id
                and (
                    record.host_admission != admission
                    or record.host_source_operation_id != self.operation_id
                )
            )
            or not self._made(record)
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
        return lineage, self._web_transfer_ownership(admission, source)

    def code_author(self) -> str:
        claim, record = self.read_at_once(
            lambda rows: (calling_code(rows, self._source(rows)), context_record(rows))
        )
        if claim is None:
            raise ContextAccessDenied("This operation was not made by code")
        name = (record.title or "").strip() or "Agent"
        return f"{name} ({record.context_id}), code {claim.code_run_id}"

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
            await self._validate_source()
            source = await self.read(
                partial(self._require_web_transfer_source, admission=admission)
            )
            if submission.operation != "web.download" or not isinstance(
                submission.identity, WebDownloadIdentity
            ):
                raise ContextAccessDenied(
                    "Web transfer admission requires its actual Handle identity"
                )
            if source.phase is not OperationPhase.EXECUTING:
                raise PermissionUnavailableError(
                    web_transfer_requirements(admission),
                    reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                )
            if (
                self._web_transfer_source_arguments(source).get("url")
                != submission.identity.url
            ):
                raise ContextAccessDenied(
                    "Web transfer Handle differs from its source URL"
                )
            await self._require_permissions_held(
                web_transfer_requirements(admission),
                ownership=self._web_transfer_ownership(admission, source),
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
        await self.access.now(self.caller)
        invoking, existing = await self.read(
            lambda rows: (
                self._source(rows),
                rows.get(OPERATION, str(submission.operation_id)),
            )
        )
        requested_at = self.clock() if existing is None else existing.requested_at
        request = record_handle_request(
            invoking, submission, admission=admission, requested_at=requested_at
        )
        if existing is not None:
            if (
                existing.context_id != request.context_id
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
            # The request is recorded: only a start may still be owed.
            if (
                existing.phase is OperationPhase.REQUEST_COMMITTED
                and not submission.defer_start
            ):
                await self.submit(self._handle_start(submission.operation_id))
            return
        await self._begin_held(request, starts=not submission.defer_start)

    async def _begin_held(self, request: RecordSyscallRequest, *, starts: bool) -> None:
        """Commit an Operation this call opened, and its start when it began."""

        command_id = handle_command_id(request.operation_id, "request")
        now = self.clock()
        await self.submit(
            Command(
                command_id=command_id,
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=request.operation_id,
                    occurred_at=now,
                    request=request,
                    started=RecordSyscallExecutionStarted(
                        operation_id=request.operation_id,
                        message_id=derive_message_id(command_id, 1),
                        occurred_at=now,
                    )
                    if starts
                    else None,
                ),
            )
        )

    def _handle_start(self, operation_id: OperationId) -> Command:
        """The start of an Operation whose request an earlier commit recorded."""

        command_id = handle_command_id(operation_id, "execution-started")
        now = self.clock()
        return Command(
            command_id=command_id,
            name=RECORD_OPERATION,
            data=RecordOperation(
                operation_id=operation_id,
                occurred_at=now,
                started=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=now,
                ),
            ),
        )

    def _made(self, record: NativeOperationRecord) -> bool:
        """Whether the code of this call opened that Operation."""

        return (
            record.context_id == self.context_id
            and record.run_id is None
            and record.origin == self.operation_origin
        )

    async def _end(self, operation_id: OperationId, end: OperationEnd) -> None:
        command_id = handle_command_id(operation_id, end.outcome.value)
        await self.commands.submit_held(
            self.context_id,
            Command(
                command_id=command_id,
                name=RECORD_OPERATION,
                data=RecordOperation(
                    operation_id=operation_id,
                    occurred_at=self.clock(),
                    end=end,
                    end_message_id=derive_message_id(command_id, 0),
                ),
            ),
            deadline=self.deadline_factory(),
        )

    async def record_handle_operation_started(self, operation_id: OperationId) -> None:
        """Commit EXECUTING for a deferred Handle operation as its worker sends."""
        async with self.coordinator.hold():
            record = await self.read(
                lambda rows: rows.get(OPERATION, str(operation_id))
            )
            if record is None or not self._made(record):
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
                self._handle_start(operation_id),
                deadline=self.deadline_factory(),
            )

    async def submit_im_setup_lifecycle(
        self, submission: IMSetupLifecycleSubmission
    ) -> None:
        """Admit a host-owned IM setup lifetime before any provider work starts."""
        async with self.coordinator.hold():
            state = await self.access.now(self.caller)
            source, existing = await self.read(
                lambda rows: (
                    self._source(rows),
                    rows.get(OPERATION, str(submission.operation_id)),
                )
            )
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
            if existing is not None:
                if (
                    not self._made(existing)
                    or existing.request != request
                    or existing.deadline_at is not None
                    or existing.host_handle_source_operation_id != self.operation_id
                ):
                    raise ContextAccessDenied(
                        "IM setup lifecycle changed its admitted request"
                    )
                if existing.phase is OperationPhase.EXECUTING:
                    return
                raise ContextAccessDenied("IM setup lifecycle was already terminal")
            command_id = handle_command_id(submission.operation_id, "request")
            await self._begin_held(
                RecordSyscallRequest(
                    context_id=self.context_id,
                    run_id=None,
                    operation_id=submission.operation_id,
                    origin=self.operation_origin,
                    request=request,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.clock(),
                    deadline_at=None,
                    host_handle_source_operation_id=self.operation_id,
                ),
                starts=True,
            )

    async def im_setup_outlives_release(self) -> bool:
        state = await self.contexts.now(self.context_id)
        return state.record.lifecycle is ContextLifecycle.OPEN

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
            state, record = await self.read(
                lambda rows: (context_now(rows), rows.get(OPERATION, str(operation_id)))
            )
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
                not self._made(record)
                or record.request.name != SyscallName("im.setup.lifecycle")
                or record_arguments.get("kind") != "im_setup_lifecycle"
                or record_arguments.get("source_operation_id") != str(self.operation_id)
            ):
                raise ContextAccessDenied(
                    "IM setup lifecycle settlement does not match its exact operation"
                )

            # A setup code started outlives that code; only its Context ends it.
            if (
                outcome is OperationOutcome.CANCELLED
                or state.record.lifecycle is not ContextLifecycle.OPEN
            ):
                outcome = OperationOutcome.CANCELLED
                error = SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("im_setup_lifecycle_cancelled"),
                    developer=DeveloperDiagnostic(
                        summary=(
                            "IM setup was cancelled because its owning Context stopped."
                        )
                    ),
                    agent_sentence=stated_text_sentence(
                        None,
                        "IM setup was cancelled because its owning Context stopped.",
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This call",
                    ),
                    details={},
                )

            if record.phase is OperationPhase.SETTLED:
                if record.outcome is OperationOutcome.SUCCEEDED:
                    return False
                if record.outcome is outcome and record.error == error:
                    return False
                raise ContextAccessDenied(
                    "IM setup lifecycle already has a different terminal outcome"
                )
            await self._end(operation_id, OperationEnd(outcome=outcome, error=error))
            return True

    async def complete_handle_operation(self, completion: HandleCompletion) -> None:
        async with self.coordinator.hold():
            record = await self._completed_by(completion)
            if not self._made(record):
                raise ContextAccessDenied(
                    "Handle completion does not match its recorded owner"
                )
            if record.outcome is None:
                await self._end(record.operation_id, _end_of(completion))

    async def complete_context_handle_operation(
        self, completion: HandleCompletion
    ) -> None:
        async with self.coordinator.hold():
            await self._validate_source()
            record = await self._completed_by(completion)
            if record.outcome is None:
                await self._end(record.operation_id, _end_of(completion))

    async def _completed_by(
        self, completion: HandleCompletion
    ) -> NativeOperationRecord:
        record = await self.read(
            lambda rows: rows.get(OPERATION, str(completion.operation_id))
        )
        if (
            record is None
            or record.context_id != self.context_id
            or record.request.name != completion.operation
            or handle_public_identity(record) != completion.identity
        ):
            raise ContextAccessDenied(
                "Handle completion does not match its recorded Context and request"
            )
        return record

    async def cancel_handle_work(self, operation_id: OperationId) -> bool:
        """End running Handle work of this Context; its driver checked the call."""

        cancel = self.services.cancel_handle_work
        return cancel is not None and await cancel(operation_id)

    def handle_operation_record(
        self, operation_id: OperationId
    ) -> OperationRecord | None:
        record = self.read_at_once(lambda rows: rows.get(OPERATION, str(operation_id)))
        return (
            record.public_record()
            if record is not None and record.context_id == self.context_id
            else None
        )

    def handle_operation_records(self) -> tuple[OperationRecord, ...]:
        """The Operations of this Context a Handle may still name."""

        return tuple(
            record.public_record()
            for record in self.read_at_once(lambda rows: rows.all(OPERATION))
        )

    def resolve_frozen_execution_registrar(
        self, source_run_id: RunId, operation_name: str
    ) -> PluginKernelOpRegistrar | None:
        """None: every Run a released build started has ended."""

        return None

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


def _code_run_named(rows: RowReader, *, identity: str) -> CodeRunRecord | None:
    """The code a namespace names by its claim, or by its Step of a released build."""

    claimed = rows.where(CODE_RUN_RECORD, "claim", identity)
    return claimed[-1] if claimed else rows.get(CODE_RUN_RECORD, identity)


def _handle_and_source(
    rows: RowReader, *, operation_id: OperationId
) -> tuple[NativeOperationRecord | None, NativeOperationRecord | None]:
    """The Operation of a Handle and the call that returned the Handle."""

    record = rows.get(OPERATION, str(operation_id))
    if record is None:
        return None, None
    source_id = record.host_handle_source_operation_id
    if source_id is not None:
        source = rows.get(OPERATION, str(source_id))
        return record, None if source_id == record.operation_id else source
    return record, record if record.returned_handle else None


def _end_of(completion: HandleCompletion) -> OperationEnd:
    if isinstance(completion, HandleCompletionWithError):
        return OperationEnd(outcome=completion.status, error=completion.error)
    return OperationEnd(
        outcome=completion.status, result=completion.result, sources=completion.sources
    )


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
