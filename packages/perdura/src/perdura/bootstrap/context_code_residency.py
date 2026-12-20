"""Open the independent Context Python residency with the Host's sandbox policy."""

import ast
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, NamedTuple, Never, Protocol

from anyio import CancelScope, Lock, move_on_after, to_thread
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.canonical_code import parse_agent_code
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextCreateOptions,
    ContextDelegateRequest,
    ContextFolderApprovalPending,
    ContextHistoryRequest,
    ContextHostOperation,
    ContextSendRequest,
    ContextTargetRequest,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.effect_deadline import (
    bind_effect_barrier,
    current_effect_barrier,
)
from perdura.abi.execution.event_operations import (
    EventCancelRequest,
    EventRegisterRequest,
    EventResumeRequest,
)
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.process_boundary import ProcessBoundaryKind
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    InteractionOperation,
)
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import NO_REQUEST_FLAGS, RequestFlags
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
    OperationOrigin,
    OperationPhase,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.abi.execution.web_transfer_admission import WebTransferAdmission
from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.execution.work_operations import (
    WorkCancelRequest as DelegatedCancelRequest,
)
from perdura.abi.execution.workdir import PRIVATE_DOWNLOADS_ROOT_RELATIVE, FileAccess
from perdura.abi.json import JsonObject, JsonValue, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import (
    ChannelHistoryIntent,
    ChannelOperation,
    ChannelSendIntent,
)
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM, context_endpoint_id
from perdura.abi.plugin.events import (
    CANCEL_EVENT_SUBSCRIPTION,
    REGISTER_EVENT_SUBSCRIPTION,
    RESUME_EVENT_SUBSCRIPTION,
    CancelEventSubscription,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    MessageEventSource,
    RegisterEventSubscription,
    ResumeEventSubscription,
    SubscriptionId,
    TimerAtSource,
    TimerCronSource,
    TimerEverySource,
    WorkItemEventSource,
    registered_subscription_id,
)
from perdura.abi.plugin.interaction_protocol import (
    INTERACTION_REQUEST_HANDLE_TYPES,
    ApprovalRequest,
    InteractionIntent,
    InteractionRequest,
    interaction_answer,
)
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionCancelledError,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
    is_person_answered_object,
)
from perdura.abi.plugin.secret_boundary import bound_secret_arguments
from perdura.abi.resource_attachment import ResourceAttachment, SubmittedResource
from perdura.abi.result_reference import PublicationFile
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.communication_message import (
    AWAIT_MESSAGE_REPLY,
    COMMUNICATION_MESSAGE_HANDLE_TYPE,
)
from perdura.abi.tool.object_reference import (
    OBJECT_GET,
    ObjectGetRequest,
    ResolvedObject,
)
from perdura.app.context_actor_access import (
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
    require_context_control_access,
)
from perdura.app.context_agent_reads import context_execution_history
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.context_conversation_dispatch import (
    ContextConversationDispatcher,
    sent_message_id,
)
from perdura.app.context_delegation import (
    Attach,
    DelegationRefused,
    delegation_result,
    terminal_result,
)
from perdura.app.context_maintenance import request_maintenance
from perdura.app.interaction_rendering import render_interaction_request
from perdura.app.interaction_use_cases import (
    agent_interaction_request_lifecycle,
    interaction_request_lifecycle,
)
from perdura.app.plugin_host.code_run_tool_surface import code_run_tools
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.tool_links import link_map_for_tools
from perdura.app.prepared_communication_targets import (
    ContextChannelTargetAuthority,
    channel_endpoints,
    channel_owner_context,
    channel_target_requirements,
)
from perdura.app.work_result_files import SubmissionFile
from perdura.bootstrap.code_run_downloads import CodeRunDownloads
from perdura.bootstrap.code_run_kernel_context import code_run_kernel_context
from perdura.bootstrap.context_python_execution import ContextPythonRuntimeFactory
from perdura.bootstrap.context_source_checks import (
    changed_context_sources,
    context_task_network,
    host_context_files,
    page_reader,
)
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_artifacts_root,
    context_runtime_root,
    context_store_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_shared_blob_owners_root,
)
from perdura.infra.runtime.context_agent_creation import (
    ContextAgentCreation,
    FolderApprovalRequired,
)
from perdura.infra.runtime.context_execution import (
    ExecuteCodeRun,
    SettleCodeRunCallback,
)
from perdura.infra.runtime.context_submission_files import (
    ManagedPublicationFileSource,
    PreparedPublicationFile,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.code_run_download import CodeRunDownload
from perdura.infra.runtime.execution.code_run_sandbox import ResidentCodeRunExecutor
from perdura.infra.runtime.execution.pre_effect_authorization import (
    AuthorizationVerdict,
    approval_verdict,
    resume_allowed,
)
from perdura.infra.runtime.execution.process_environment_preparation import (
    capture_startup_task_dotenv,
)
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_runtime_factory import (
    recorded_handle_authorities,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    BoundVfsSyscallExecutor,
    RecordedSandboxSyscallDispatcher,
    normalize_vfs_error,
    step_operation_origin,
)
from perdura.infra.runtime.execution.run_communication_operations import (
    channel_history_page,
    required_text,
)
from perdura.infra.runtime.execution.run_interaction_operations import (
    PermissionApprovalIntent,
    approval_card,
    honor_denied_answers,
    interaction_request,
    missing_permission,
    requested_requirements,
)
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.execution.run_owned_operation_factory import (
    CodeRunIMAdmission,
    CodeRunOperations,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.code_run_context import CONTEXT_READ, MAINTAIN
from perdura.infra.runtime.sandbox.code_run_protocol import CodeRunFileLimit
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
)
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)
from perdura.infra.runtime.source_reconciliation import SourceBasis, SourceRefused
from perdura.infra.telemetry.otel import get_tracer
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.queries import (
    channel_by_id,
    context_operator_channel,
    interaction_response_for,
    members_for_channel,
    message_by_id,
    pending_permission_request,
)
from perdura.kernel.context.code_run_definitions import (
    code_run_settlement_command_id,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStopPoint,
    CodeRunSubmission,
)
from perdura.kernel.context.context_editing import context_view
from perdura.kernel.context.conversation_projection import claimed_answer
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.events.commands import (
    first_event_timer_due,
    resumed_timer_due,
)
from perdura.kernel.context.events.models import (
    EventSubscriptionNotOwned,
    EventSubscriptionRecord,
    RuntimeSubscriptionNotCancellable,
)
from perdura.kernel.context.events.registration import (
    refuse_personal_source,
    subscription_list_row,
    subscription_row,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.observation import active_agent_subscriptions
from perdura.kernel.context.operation_source import (
    CodeRunCaller,
    calling_code,
    calls_left_by_code,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCancelled,
    WorkCompleted,
    WorkState,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.projection import (
    project_work_item_handle_data,
    project_work_terminal_fact,
)
from perdura.kernel.context.work.publications import PublishedResult
from perdura.kernel.context.work.records import (
    WorkCancellationOutcome,
    WorkCancellationReason,
    WorkItemRecord,
    WorkReturn,
)
from perdura.kernel.context.work.returns import WorkReturnRefused
from perdura.kernel.context.work.waits import work_wait_ended, work_wait_for
from perdura.kernel.execution.code_run_context import code_run_context_binding
from perdura.kernel.execution.context_state_elements import (
    WorkspaceReading,
    workspace_reading,
)
from perdura.kernel.execution.handle_recovery import plan_handle_recovery
from perdura.kernel.execution.inference_prompt import ChangedSource
from perdura.kernel.execution.namespace_generation import (
    NamespaceCodeRunOwner,
    NamespaceGenerationCommit,
)
from perdura.kernel.execution.namespace_publication import NamespacePublication
from perdura.kernel.execution.namespace_state import CodeRunContextBinding
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_namespace_restore,
)
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
    work_item_id_forms,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    project_operation_result,
)
from perdura.kernel.run.generation_recovery import (
    namespace_lineage,
    read_latest_namespace_generation,
)
from perdura.kernel.run.runtime_projection import (
    call_limit_sentence,
    code_call_security,
    code_run_security,
    flags_for_a_child,
    instance_flags,
    limit_sentence,
    narrower_sandbox,
    submitting_request,
    with_run_security,
)
from perdura.primitive.durable_io import make_directories
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
    WorkItemId,
)
from perdura.primitive.object_identity import ObjectKind, is_short_object_id
from pydantic import BaseModel, ConfigDict, Field, ValidationError

if TYPE_CHECKING:
    from perdura.plugins.builtin.web.driver import (
        PreparedDownloadStart,
        WebDownloadDriver,
    )
    from perdura.plugins.tool.download_files import DownloadDestination

_WORK_ITEM_MUTATIONS = frozenset(
    {CREATE_WORK, START_WORK, UPDATE_WORK, COMPLETE_WORK, CANCEL_WORK}
)


def _created_work_item_id(work: WorkState, operation_id: str) -> WorkItemId:
    """The WorkItem one create Operation owns, in the form already recorded."""

    short, legacy = work_item_id_forms(operation_id)
    return legacy if work.get(legacy) is not None else short


def _work_item_value(item: WorkItemRecord) -> JsonObject:
    """A WorkItem as a delegator's handle reads it."""

    return {
        "context_id": str(item.context_id),
        "work_item_id": str(item.work_item_id),
        "goal": item.goal,
        "phase": item.phase.value,
        **({} if item.progress is None else {"progress": item.progress}),
    }


def _delegated_item_value(owner: ContextState, item: WorkItemRecord) -> JsonObject:
    """A settled item as its delegator reads it, with the delivered file names.

    ``attachments`` name versions only the owner can attach; the delegator's
    receipt already carries the files.
    """

    value = project_work_item_handle_data(
        owner.work,
        item.work_item_id,
        user_timezone=None,
        ref_locations={},
        results=owner.results,
    )
    result = value["result"]
    if isinstance(result, dict):
        value["result"] = {
            key: field for key, field in result.items() if key != "attachments"
        }
    return value


def _settled_input(state: ContextState, delegation_id: MessageId) -> JsonObject:
    """The input a delegation's result became, for the wait that takes it."""

    for item in state.conversation_inputs:
        if item.channel_id is not None:
            continue
        frame = state.inbox.frame(item.message_id)
        if (
            frame.meta.name == DELEGATION_SETTLED
            and isinstance(frame.payload, dict)
            and frame.payload.get("delegation_id") == str(delegation_id)
        ):
            return {"claimed_input": str(item.source_message_id)}
    return {}


class WorkCreationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    goal: str = Field(min_length=1)
    done_when: tuple[str, ...]
    initial_refs: tuple[MessageId, ...] = ()


class WorkCompletionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId = Field(min_length=1)


class WorkSettlementRequest(WorkCompletionRequest):
    files: tuple[str, ...] = ()
    title: str | None = None
    result: WorkReturn | None = None


class WorkUpdateRequest(WorkCompletionRequest):
    goal: str | None = None
    done_when: tuple[str, ...] | None = None
    waiting_for: str | None = Field(default=None, min_length=1)
    progress: str | None = Field(default=None, max_length=400)


class WorkCancelRequest(WorkCompletionRequest):
    result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED
    note: str | None = None


_TIMER_SOURCES = (TimerAtSource, TimerEverySource, TimerCronSource)

_CREATION_OPERATIONS = frozenset(
    {ContextHostOperation.CREATE.value, ContextHostOperation.OPEN.value}
)

_SUBSCRIPTION_CONTROLS = frozenset(
    {EventOperation.LIST, EventOperation.CANCEL, EventOperation.RESUME}
)


class CodeHandleRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    operation_id: OperationId = Field(min_length=1)
    settle_seconds: float | None = Field(default=0, ge=0, allow_inf_nan=False)


class CodeCardQuery(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    request_message_id: MessageId = Field(min_length=1)
    interaction_intent: InteractionIntent


# The cards a CodeRun asks a person.
_CARD_OPERATIONS = frozenset(
    {
        InteractionOperation.REQUEST_APPROVAL.value,
        InteractionOperation.REQUEST_CONFIRMATION.value,
        InteractionOperation.COLLECT_INPUT.value,
        InteractionOperation.COLLECT_SECRET.value,
        InteractionOperation.CHOOSE_ONE.value,
        InteractionOperation.CHOOSE_MANY.value,
    }
)

# Effects that are one commit in the same hold as their comparison, with
# nothing prepared before it: one comparison settles whether they happen.
_COMPARED_AT_COMMIT = _CARD_OPERATIONS | {
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
    COMPLETE_WORK,
    EventOperation.REGISTER,
    EventOperation.CANCEL,
    EventOperation.RESUME,
}


_CHANNEL_HISTORY = frozenset(
    {ChannelOperation.MESSAGES.value, ChannelOperation.THREAD.value}
)


class CodeDownloadCancel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    operation_id: OperationId = Field(min_length=1)
    download_id: str = Field(min_length=1)


async def _already_started() -> None:
    """The entry of a wait, which its recorder already marked."""


def _authorization(
    state: ContextState, operation_id: OperationId
) -> OperationAuthorization | None:
    operation = state.current_operations.get(operation_id)
    return None if operation is None else operation.authorization


def _require_live_code_run_operation(
    state: ContextState, origin: CodeRunOperationOrigin, operation_id: OperationId
) -> None:
    """Refuse a read unless it is the current operation of a live CodeRun."""

    claim = state.code_runs.running_claim(origin.claim_message_id)
    operation = state.current_operations.get(operation_id)
    if (
        state.record.lifecycle is not ContextLifecycle.OPEN
        or state.record.paused
        or claim is None
        or claim.claim_id != origin.claim_message_id
        or claim.goal_revision != state.code_runs.goal_revision.value
        or operation is None
        or operation.origin != origin
        or operation.phase is not OperationPhase.EXECUTING
    ):
        raise PermissionError("This read requires its live CodeRun operation")


def _local_object(state: ContextState, object_id: str) -> ResolvedObject | None:
    """The Handle of one message, WorkItem, Channel or subscription of this Context."""

    own = context_endpoint_id(state.record.context_id)
    posted = message_by_id(state.communication, MessageId(object_id))
    if posted is not None:
        if isinstance(posted.content, InteractionRequestContent):
            return ResolvedObject(
                handle_type=INTERACTION_REQUEST_HANDLE_TYPES[
                    posted.content.request.intent
                ],
                fields={"message_id": object_id},
            )
        if posted.sender_endpoint_id == own:
            return ResolvedObject(
                handle_type=COMMUNICATION_MESSAGE_HANDLE_TYPE,
                fields={"message_id": object_id},
            )
        sender = state.communication.endpoint(posted.sender_endpoint_id)
        descriptor = sender.endpoint.descriptor
        return ResolvedObject(
            handle_type="ChannelHandle",
            fields={
                "channel_id": str(posted.channel_id),
                "owner_context_id": str(state.record.context_id),
                "reply_to_message_id": object_id,
                "person_present": isinstance(descriptor, ImEndpointDescriptor)
                and bool(descriptor.session),
            },
        )
    item = state.work.get(WorkItemId(object_id))
    if item is not None:
        return ResolvedObject(
            handle_type="WorkItemHandle",
            fields={
                "context_id": str(item.context_id),
                "work_item_id": object_id,
                "goal": item.goal,
                "phase": item.phase.value,
            },
        )
    channel = channel_by_id(state.communication, ChannelId(object_id))
    if channel is not None and state.communication.is_member(ChannelId(object_id), own):
        return ResolvedObject(
            handle_type="ChannelHandle",
            fields={
                "channel_id": object_id,
                "owner_context_id": str(state.record.context_id),
                "person_present": any(
                    resolve_endpoint_authority(member.endpoint.descriptor)
                    is MessageAuthority.USER
                    for member in members_for_channel(
                        state.communication, ChannelId(object_id)
                    )
                ),
            },
        )
    if any(
        str(row.subscription_id) == object_id
        for row in active_agent_subscriptions(state)
    ):
        return ResolvedObject(
            handle_type="EventSubscriptionHandle",
            fields={"subscription_id": object_id},
        )
    return None


async def workspace_readings(
    runtime: ContextPythonRuntimeFactory, personal_id: ContextId
) -> tuple[WorkspaceReading, ...]:
    """Personal's open Workspaces, each read from its own current state."""

    readings: list[WorkspaceReading] = []
    for entry in runtime.catalog.state.contexts.entries:
        intent = entry.intent
        if (
            entry.phase is not ContextProvisioningPhase.READY
            or intent.parent_context_id != personal_id
            or intent.layer is not AgentRole.WORKSPACE
        ):
            continue
        try:
            # The metadata alone tells a closed Workspace, so none is opened.
            metadata = await runtime.contexts.read_routing_metadata(intent.context_id)
            if metadata.lifecycle is not ContextLifecycle.OPEN:
                continue
            state = await runtime.contexts.current(intent.context_id)
        except ContextRuntimeUnavailableError:
            continue
        readings.append(workspace_reading(state))
    return tuple(readings)


class _ChannelRequirements(NamedTuple):
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    targets: tuple[DirectDeliveryTarget, ...]
    members: tuple[EndpointId, ...]


class PublicationFiles(Protocol):
    """The files this Context may send, as its process or the Host sees them."""

    @property
    def projection(self) -> ContextFilesystemProjection: ...

    def read(self, path: str, policy: CurrentFilePolicy) -> PreparedPublicationFile: ...


class CodeCallOperations(Protocol):
    """The Host operations of one recorded call this Context's code made."""

    async def __call__(
        self, operation_id: OperationId, origin: CodeRunOperationOrigin
    ) -> RunOwnedOperationExecutor: ...


_SEND_REASON = "Send to every exact Channel counterpart before reading outgoing files"


# The operations of code that the drivers carry out, as they do for a Step.
_SHARED_OPERATIONS = frozenset(
    {
        *(operation.value for operation in InteractionOperation),
        *_WORK_ITEM_MUTATIONS,
        EventOperation.REGISTER.value,
        *(operation.value for operation in _SUBSCRIPTION_CONTROLS),
        ChannelOperation.SEND.value,
        ChannelOperation.MESSAGES.value,
        ChannelOperation.THREAD.value,
    }
)


@dataclass(frozen=True)
class _CodeSubmissionFiles:
    """Read what code publishes through the files its own process holds."""

    publications: PublicationFiles
    policy: CurrentFilePolicy

    async def read_held(
        self, caller: ContextCaller | CodeRunCaller, path: str
    ) -> SubmissionFile:
        if caller.context_id != self.policy.context_id:
            raise PermissionError("Publication belongs to another Context")
        file = await to_thread.run_sync(self.publications.read, path, self.policy)
        return SubmissionFile(
            name=file.name,
            content=file.content,
            media_type=file.media_type,
            location=file.location,
            canonical_path=file.canonical_path,
        )


@dataclass(frozen=True)
class _CallSources:
    """Compare the sources of one call where its effect commits."""

    effects: "ContextCodeEffects"
    operation_id: OperationId
    asked: OperationAuthorization | None

    @property
    def versions(self) -> tuple[SourceRead, ...]:
        basis = self.effects.basis
        return () if basis is None else basis.versions

    async def confirm_pages(self) -> None:
        effects = self.effects
        state = await effects.runtime.contexts.current(effects.context_id)
        if _authorization(state, self.operation_id) != self.asked:
            # The wait may have been long, so its pages are asked again.
            await effects._confirm_pages()

    async def confirm_held(self) -> None:
        await self.effects._confirm_sources_held()


@dataclass(frozen=True)
class ContextCodeEffects:
    runtime: ContextPythonRuntimeFactory
    context_id: ContextId
    publications: PublicationFiles
    conversations: ContextConversationDispatcher
    downloads: "WebDownloadDriver"
    network: TaskEgressAuthority
    capabilities: ContextCapabilitiesQuery
    creation: ContextAgentCreation
    operations: CodeCallOperations
    # The resident process of running code; a call that outlived its code has none.
    process: SandboxProcess | None
    # What the call being executed rests on, None when it named nothing.
    basis: SourceBasis | None = None
    # The flags of the code whose call is being executed.
    security: RequestFlags = NO_REQUEST_FLAGS

    def crosses_effect_barrier(self, name: str) -> bool:
        """A driver checks permissions first, then marks entry.

        A wait is under way from its record on: what it waits for is its own
        even when the Host stops before the driver is reached.
        """

        return name in _SHARED_OPERATIONS and name not in WAIT_ONLY_SYSCALLS

    async def _file_policy(self, state: ContextState) -> CurrentFilePolicy:
        """This Context's current policy under the flags of the calling code."""

        return with_run_security(
            await self.runtime.configurations.runtime_file_policy(state),
            self.security,
        )

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome:
        del step_index
        state = await self.runtime.contexts.snapshot(self.context_id)
        operation = state.operations.require(operation_id)
        effects = replace(self, security=code_call_security(state, operation))
        try:
            if request.based_on:
                effects = await effects._resting_on(request, operation_id)
            if request.name in _SHARED_OPERATIONS:
                outcome = await effects._through_drivers(
                    request, operation_id, origin, step_id, deadline
                )
            else:
                outcome = await effects._perform(
                    request, operation_id, origin, deadline
                )
        except SourceRefused as refusal:
            return RecordedSyscallFailure(error=refusal.error)
        if (
            isinstance(outcome, RecordedSyscallFailure)
            and outcome.error.category is SyscallErrorCategory.POLICY
            and (reason := call_limit_sentence(state, operation)) is not None
        ):
            outcome = outcome.model_copy(
                update={
                    "error": outcome.error.model_copy(
                        update={
                            "agent_sentence": f"{outcome.error.agent_sentence} {reason}"
                        }
                    )
                }
            )
        return outcome

    async def _cancel_delegated(
        self, request: DelegatedCancelRequest, operation_id: OperationId
    ) -> JsonObject:
        if request.context_id is None:
            raise PermissionError("A delegated WorkItem names its owner")
        item = await self.conversations.request_cancel_from_code(
            self.context_id,
            request.context_id,
            request.work_item_id,
            operation_id=operation_id,
            reason=request.note,
            occurred_at=self.runtime.clock(),
        )
        return {**_work_item_value(item), "active_subscriptions": []}

    async def _through_drivers(
        self,
        request: SyscallRequest,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> RecordedSyscallOutcome:
        """Carry the call out as a Step's call is: by the driver of its name."""

        if not isinstance(origin, CodeRunOperationOrigin):
            raise PermissionError("A call of code requires its current CodeRun")
        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(self.context_id)
            policy = await self._file_policy(state)
            configuration = await runtime.configurations.configuration_for_held(state)
            selected = runtime.configurations.runtime_for(configuration)
        operations = replace(
            await self.operations(operation_id, origin),
            sources=None
            if self.basis is None
            else _CallSources(
                self,
                operation_id,
                _authorization(state, operation_id),
            ),
        )
        operations = replace(
            operations,
            services=replace(
                operations.services,
                submission_files=_CodeSubmissionFiles(self.publications, policy),
                cancel_delegated=self._cancel_delegated,
            ),
        )
        context = await code_run_kernel_context(
            runtime,
            request=request,
            operations=operations,
            configuration=configuration,
            policy=policy,
            security=self.security,
            filesystem=self.publications.projection,
            process=self.process,
            network=None,
            deadline=deadline,
        )
        with (
            nullcontext()
            if self.crosses_effect_barrier(request.name)
            else bind_effect_barrier(_already_started)
        ):
            return await BoundVfsSyscallExecutor(
                dispatcher=selected.dispatcher, context_factory=lambda **_call: context
            ).execute(
                request,
                operation_id=operation_id,
                origin=origin,
                step_id=step_id,
                deadline=deadline,
            )

    async def _resting_on(
        self, request: SyscallRequest, operation_id: OperationId
    ) -> "ContextCodeEffects":
        """These effects bound to the sources a call names.

        ``_confirm_sources_held`` compares them where the effect commits. A
        call that prepares something first is also compared here, so a stale
        one prepares nothing.
        """

        state = await self.runtime.contexts.snapshot(self.context_id)
        operation = state.operations.get(operation_id)
        claim = None if operation is None else calling_code(state, operation)
        if claim is None:
            raise PermissionError("based_on requires its current CodeRun")
        effects = replace(self, basis=SourceBasis.of(state, request.based_on, claim))
        await effects._confirm_pages()
        if request.name not in _COMPARED_AT_COMMIT:
            async with self.runtime.coordinator.hold():
                await effects._confirm_sources_held()
        return effects

    async def _confirm_pages(self) -> None:
        """Refuse a call when a page it rests on changed. Asks the pages."""

        if self.basis is not None:
            await self.basis.require_pages(
                page_reader(self.runtime, self.context_id, self.network)
            )

    async def _confirm_sources_held(self) -> None:
        """Refuse the effect about to commit when a source it rests on changed."""

        if self.basis is None:
            return
        runtime = self.runtime
        runtime.coordinator.require_held()
        state = await runtime.contexts.current(self.context_id)
        policy = await self._file_policy(state)
        await self.basis.require_held(
            state, lambda path: self.publications.read(path, policy).content
        )

    async def _perform(
        self,
        request: SyscallRequest,
        operation_id: OperationId,
        origin: OperationOrigin,
        deadline: LocalDeadline,
    ) -> RecordedSyscallOutcome:
        if request.name == ContextHostOperation.SEND:
            try:
                send = ContextSendRequest.model_validate(request.arguments)
                value = await self._send_agent(send, origin, operation_id)
            except (OSError, ValueError, LookupError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name == ContextHostOperation.DELEGATE:
            try:
                delegate = ContextDelegateRequest.model_validate(request.arguments)
                item = await self.conversations.delegate_from_code_operation(
                    self.context_id,
                    origin,
                    operation_id,
                    delegate,
                    attach=self._attacher(delegate.files, delegate.context_id),
                )
            except (DelegationRefused, WorkReturnRefused) as refusal:
                return RecordedSyscallFailure(
                    error=expected_syscall_error(
                        str(refusal),
                        category=SyscallErrorCategory.POLICY,
                        code=SyscallErrorCode("delegate_refused"),
                        summary=str(refusal),
                        details={},
                    )
                )
            except (OSError, ValueError, LookupError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(
                result=SyscallResult(value=_work_item_value(item))
            )
        if request.name in _CREATION_OPERATIONS:
            try:
                created = await self._create_agent(
                    request, origin, operation_id, deadline
                )
            except (OSError, ValueError, LookupError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=created))
        if request.name == ChannelOperation.SEND.value:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("A message requires its current CodeRun")
                intent = ChannelSendIntent.model_validate(request.arguments)
                value = await self._send_channel(intent, origin, operation_id)
            except PermissionCancelledError:
                # Its recorder settles a call cancelled before it started.
                raise
            except (PermissionDeniedError, ValidationError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            except PermissionError as refusal:
                return RecordedSyscallFailure(
                    error=expected_syscall_error(
                        str(refusal),
                        category=SyscallErrorCategory.POLICY,
                        code=SyscallErrorCode("channel_send_refused"),
                        summary=str(refusal),
                        details={},
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name == "web.download":
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("A download requires its current CodeRun")
                value = await self._start_download(request, origin, operation_id)
            except (OSError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name == "web.download_cancel":
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError(
                        "Download cancellation requires its current CodeRun"
                    )
                cancel = CodeDownloadCancel.model_validate(request.arguments)
                async with self.runtime.coordinator.hold():
                    target = await self._download_access_held(
                        cancel.operation_id,
                        origin,
                        operation_id,
                        resource_kind="web_download",
                        level=PermissionLevel.READ_WRITE,
                    )
                value = validate_json_object_projection(
                    await self.downloads.cancel_download(target, cancel.download_id),
                    location="CodeRun download cancellation",
                )
            except (OSError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name == "operation.result.read":
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("A Handle read requires its current CodeRun")
                read = CodeHandleRead.model_validate(request.arguments)
                value = await self._read_handle_result(read, origin, operation_id)
            except (PermissionError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name in _CARD_OPERATIONS:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("A card requires its current CodeRun")
                if not isinstance(request.arguments, dict):
                    raise ValueError("A card's arguments are a JSON object")
                value = await self._post_card(
                    InteractionOperation(request.name),
                    request.arguments,
                    origin,
                    operation_id,
                    deadline,
                )
            except (PermissionDeniedError, ValidationError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            except PermissionError as refusal:
                return RecordedSyscallFailure(
                    error=expected_syscall_error(
                        str(refusal),
                        category=SyscallErrorCategory.POLICY,
                        code=SyscallErrorCode("card_refused"),
                        summary=str(refusal),
                        details={},
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name in {
            InteractionOperation.GET.value,
            InteractionOperation.STATE.value,
        }:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("A card read requires its current CodeRun")
                query = CodeCardQuery.model_validate(request.arguments)
                value = (
                    await self._await_card_answer(query, origin, operation_id)
                    if request.name == InteractionOperation.GET.value
                    else await self._card_state(query, origin, operation_id)
                )
            except (PermissionError, ValidationError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name == AWAIT_MESSAGE_REPLY:
            try:
                arguments = request.arguments
                anchor = (
                    arguments.get("message_id") if isinstance(arguments, dict) else None
                )
                if not isinstance(origin, CodeRunOperationOrigin) or not isinstance(
                    anchor, str
                ):
                    raise PermissionError(
                        "Reply waiting requires a CodeRun and a message id"
                    )
                result = await self._await_message_reply(
                    MessageId(anchor), origin, operation_id
                )
            except (PermissionError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=result))
        if request.name == OBJECT_GET:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("me.get requires a CodeRun claim")
                lookup = ObjectGetRequest.model_validate(request.arguments)
                resolved = await self._get_object(lookup, origin, operation_id)
            except (LookupError, PermissionDeniedError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(
                result=SyscallResult(value=resolved.model_dump(mode="json"))
            )
        if request.name in {CONTEXT_READ, MAINTAIN}:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("me.context requires a CodeRun claim")
                if request.name == CONTEXT_READ:
                    value = await self._read_context(origin, operation_id)
                else:
                    reason = (
                        request.arguments.get("reason")
                        if isinstance(request.arguments, dict)
                        else None
                    )
                    if not isinstance(reason, str) or not reason.strip():
                        raise ValueError("me.maintain(reason) takes a reason")
                    value = await self._request_maintenance(
                        reason, origin, operation_id, deadline
                    )
            except (PermissionError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name == ContextHostOperation.HISTORY:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("History requires a CodeRun claim")
                history = ContextHistoryRequest.model_validate(request.arguments)
                result = await self._read_agent_history(history, origin, operation_id)
            except (LookupError, PermissionDeniedError, OSError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=result))
        if request.name == ContextHostOperation.CAPABILITIES:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("Capabilities require a CodeRun claim")
                target = ContextTargetRequest.model_validate(request.arguments)
                result = await self._read_capabilities(target, origin, operation_id)
            except (LookupError, PermissionDeniedError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=result))
        if request.name == EventOperation.REGISTER:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("Event registration requires a CodeRun claim")
                registration = EventRegisterRequest.model_validate(request.arguments)
                value = await self._register_event_code(
                    registration, origin, operation_id, deadline
                )
            except (PermissionError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name in _SUBSCRIPTION_CONTROLS:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("Subscriptions are read from a CodeRun")
                value = await self._control_subscription(
                    EventOperation(str(request.name)),
                    request.arguments,
                    origin,
                    operation_id,
                    deadline,
                )
            except (PermissionError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if str(request.name) in _WORK_ITEM_MUTATIONS:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("WorkItem writes require a CodeRun claim")
                value = await self._mutate_work_item(
                    request, origin, operation_id, deadline
                )
            except (PermissionDeniedError, OSError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name == "work.await_completion":
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("WorkItem waiting requires a CodeRun claim")
                target = WorkCompletionRequest.model_validate(request.arguments)
                value = await self._await_work_completion(target, origin, operation_id)
            except (PermissionDeniedError, ValidationError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            except PermissionError as refusal:
                return RecordedSyscallFailure(
                    error=expected_syscall_error(
                        str(refusal),
                        category=SyscallErrorCategory.POLICY,
                        code=SyscallErrorCode("work_completion_refused"),
                        summary=str(refusal),
                        details={},
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        if request.name in _CHANNEL_HISTORY:
            try:
                if not isinstance(origin, CodeRunOperationOrigin):
                    raise PermissionError("A Channel read requires its current CodeRun")
                value = await self._read_channel(
                    ChannelOperation(request.name),
                    ChannelHistoryIntent.model_validate(request.arguments),
                    origin,
                    operation_id,
                )
            except (LookupError, PermissionDeniedError, OSError, ValueError) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        raise PermissionError("This operation has no CodeRun authority")

    async def _send_channel(
        self,
        intent: ChannelSendIntent,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        """Post one message from this Context on a Channel it belongs to.

        This is the only way code speaks: the model's own text reaches nobody.
        A secret reference in place of the text is posted as its name.
        """

        text = str(intent.text)
        runtime = self.runtime
        channel_id = intent.channel_id
        command_id = CommandId(
            derive_intent_digest("native-code.channel-send", str(operation_id))
        )
        message_id = derive_message_id(command_id, 0)
        barrier = current_effect_barrier()
        if barrier is None:
            raise RuntimeError("A message from code requires its effect barrier")
        async with runtime.coordinator.hold():
            state, _ = await self._channel_send_held(intent, operation_id)
            checked = await self._channel_requirements_held(
                state, channel_id, PermissionLevel.READ_WRITE
            )
        operations = await self.operations(operation_id, origin)
        # A missing approval is waited for here, before a file is read.
        asked = _authorization(state, operation_id)
        await operations.require_permissions(
            checked.requirements, ownership=checked.ownership, reason=_SEND_REASON
        )
        state = await runtime.contexts.current(self.context_id)
        if _authorization(state, operation_id) != asked:
            # The wait may have been long, so its pages are asked again.
            await self._confirm_pages()
        occurred_at = runtime.clock()
        attach = self._attacher(intent.files, self.context_id)
        async with runtime.coordinator.hold():
            attachments = (
                () if attach is None else await attach(command_id, occurred_at)
            )
        await operations.admit_prepared_effect(
            checked.requirements,
            ownership=checked.ownership,
            reason=_SEND_REASON,
            claim=barrier,
        )
        async with runtime.coordinator.hold():
            state, code_run_id = await self._channel_send_held(intent, operation_id)
            targets, members = await self._require_channel_held(
                state, channel_id, PermissionLevel.READ_WRITE
            )
            await self._confirm_sources_held()
            await runtime.contexts.submit(
                self.context_id,
                Command(
                    command_id=command_id,
                    name=POST_MESSAGE,
                    data=PostCommunicationMessage(
                        channel_id=channel_id,
                        sender_endpoint_id=context_endpoint_id(self.context_id),
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT, text=text
                        ),
                        attachments=attachments,
                        message_id=message_id,
                        occurred_at=occurred_at,
                        reply_to=(
                            MessageId(intent.reply_to_message_id)
                            if intent.reply_to_message_id
                            else None
                        ),
                        origin=None,
                        alert=intent.alert,
                        code_run_id=code_run_id,
                        delivery_targets=targets,
                        expected_members=members,
                    ),
                ),
                deadline=runtime.deadline(),
            )
        return {
            "channel_id": str(channel_id),
            "message_id": str(message_id),
            "text": text,
            "reply_to_message_id": intent.reply_to_message_id,
        }

    async def _channel_send_held(
        self, intent: ChannelSendIntent, operation_id: OperationId
    ) -> tuple[ContextState, str]:
        """The Context and the CodeRun whose call may speak on this Channel."""

        runtime = self.runtime
        await runtime.configurations.require_context_access_held(self.context_id)
        state = await runtime.contexts.current(self.context_id)
        operation = state.current_operations.get(operation_id)
        claim = None if operation is None else calling_code(state, operation)
        if claim is None:
            raise PermissionError("A message requires its current CodeRun")
        self._require_member(state, intent.channel_id)
        if intent.reply_to_message_id:
            original = message_by_id(
                state.communication, MessageId(intent.reply_to_message_id)
            )
            if original is None or original.channel_id != intent.channel_id:
                raise PermissionError(
                    "A reply must answer a message of the same Channel"
                )
        return state, str(claim.code_run_id)

    def _require_member(self, state: ContextState, channel_id: ChannelId) -> None:
        if not state.communication.is_member(
            channel_id, context_endpoint_id(self.context_id)
        ):
            raise PermissionError("This Agent is not a member of the Channel")

    async def _channel_requirements_held(
        self, state: ContextState, channel_id: ChannelId, level: PermissionLevel
    ) -> _ChannelRequirements:
        """What the Channel and every account and peer behind it require."""

        runtime = self.runtime
        configuration = await runtime.configurations.configuration_for_held(state)
        return _ChannelRequirements(
            *await channel_target_requirements(
                ContextChannelTargetAuthority(
                    state,
                    configuration,
                    runtime.configurations.runtime_for(configuration).registry,
                    runtime.secret_backend,
                    await runtime.im_operations(self.context_id),
                    LOCAL_INSTANCE_ID,
                ),
                channel_owner=channel_owner_context(state, channel_id),
                channel_id=channel_id,
                sender_endpoint_id=context_endpoint_id(self.context_id),
                endpoints=channel_endpoints(state, channel_id),
                level=level,
            )
        )

    async def _require_channel_held(
        self, state: ContextState, channel_id: ChannelId, level: PermissionLevel
    ) -> tuple[tuple[DirectDeliveryTarget, ...], tuple[EndpointId, ...]]:
        """Check the Channel and every account and peer behind it.

        Returns the checked delivery targets and the Channel's members, which a
        post states so its commit and each delivery hold to what was checked.
        """

        policy = await self._file_policy(state)
        checked = await self._channel_requirements_held(state, channel_id, level)
        decision = policy.resolve(checked.requirements, ownership=checked.ownership)
        if not decision.permits_effect:
            raise PermissionDeniedError(
                tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                refusal=decision.refusal,
            )
        if level is PermissionLevel.READ_WRITE:
            # Delivery refuses a withdrawn account, so the call says it here
            # instead of reporting a message that would never leave.
            accounts = tuple(
                PermissionRequirement(
                    object=binding.account, level=PermissionLevel.READ_WRITE
                )
                for target in checked.targets
                if isinstance(target.provider_target, ImDeliveryTarget)
                and isinstance(
                    binding := target.provider_target.binding,
                    PreparedAccountDeliveryBinding,
                )
            )
            withdrawn = policy.resolve(accounts, ownership=accounts)
            if withdrawn.denied:
                raise PermissionDeniedError(withdrawn.denied, refusal=withdrawn.refusal)
        return checked.targets, checked.members

    async def _read_channel(
        self,
        operation: ChannelOperation,
        intent: ChannelHistoryIntent,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        """One page of a Channel this Agent belongs to, or of a thread in it."""

        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.snapshot(self.context_id)
            _require_live_code_run_operation(state, origin, operation_id)
            await runtime.configurations.require_context_access_held(self.context_id)
            self._require_member(state, intent.channel_id)
            await self._require_channel_held(
                state, intent.channel_id, PermissionLevel.READ
            )
        return channel_history_page(
            state,
            operation,
            intent,
            private_root=self.publications.projection.shared_root,
        )

    async def _create_agent(
        self,
        request: SyscallRequest,
        origin: OperationOrigin,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> JsonObject:
        if not isinstance(origin, CodeRunOperationOrigin):
            raise PermissionError("Agent creation requires its current CodeRun")
        operation = ContextHostOperation(str(request.name))
        options = ContextCreateOptions.model_validate(request.arguments)
        async with self.runtime.coordinator.hold():
            state = await self.conversations.require_code_operation_held(
                self.context_id, origin, operation_id, operation
            )
            await self._confirm_sources_held()
            policy = await self._file_policy(state)
            answer = await self.creation.create_from_code_held(
                state,
                options,
                operation,
                operation_id=operation_id,
                instance_id=policy.instance_id,
                child_flags=flags_for_a_child(
                    self.security,
                    instance=instance_flags(
                        await self.runtime.configurations.runtime_file_policy(state)
                    ),
                ),
            )
            if isinstance(answer, FolderApprovalRequired):
                answer = await self._ask_for_folder_held(
                    state, answer, origin, operation_id, deadline
                )
        return validate_json_object_projection(
            answer.model_dump(mode="json"), location="Agent creation receipt"
        )

    def _attacher(self, files: tuple[str, ...], target_id: ContextId) -> Attach | None:
        """Copy the files a message from this Agent carries into its receiver.

        It runs immediately before the message commits, so it is also where
        the sources the message rests on are confirmed.
        """

        if not files and self.basis is None:
            return None
        runtime = self.runtime

        async def attach(
            command_id: CommandId, occurred_at: OccurredAt
        ) -> tuple[ResourceAttachment, ...]:
            runtime.coordinator.require_held()
            if not files:
                await self._confirm_sources_held()
                return ()
            state = await runtime.contexts.current(self.context_id)
            policy = await self._file_policy(state)
            prepared = {}
            source = runtime.authorities.resources(self.context_id)
            for path in dict.fromkeys(files):
                if path.startswith("result:"):
                    version = await runtime.contexts.get_message(
                        self.context_id, MessageId(path.removeprefix("result:"))
                    )
                    if version is None or not isinstance(
                        published := version[2].data, PublishedResult
                    ):
                        raise ValueError(f"Delivered file version is absent: {path}")
                    if published.ref.context_id != self.context_id:
                        raise PermissionError(
                            "Result attachment belongs to another Context"
                        )
                    resource = published.file.resource
                    state.resources.require(resource.resource_id)
                    record = source.resolve_record(resource.resource_id)
                    prepared[path] = (
                        resource.name,
                        record.media_type,
                        source.read(resource.resource_id),
                    )
                else:
                    file = await to_thread.run_sync(
                        self.publications.read, path, policy
                    )
                    prepared.setdefault(
                        file.canonical_path, (file.name, file.media_type, file.content)
                    )
            await self._confirm_sources_held()
            target = runtime.authorities.resources(target_id)
            attachments = []
            for key, (name, media_type, content) in prepared.items():
                resource_id = await target.register(
                    idempotency_key=IdempotencyKey(
                        derive_intent_digest("context.send.file", str(command_id), key)
                    ),
                    data=content,
                    media_type=media_type,
                    occurred_at=occurred_at,
                )
                attachments.append(
                    ResourceAttachment(resource_id=resource_id, name=name)
                )
            return tuple(attachments)

        return attach

    async def _send_agent(
        self,
        send: ContextSendRequest,
        origin: OperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        message_id = await self.conversations.send_from_code_operation(
            self.context_id,
            origin,
            operation_id,
            send,
            attach=self._attacher(send.files, send.context_id),
        )
        return {
            "message_id": str(message_id),
            "channel_id": str(
                parent_context_channel_id(send.context_id, self.context_id)
            ),
        }

    async def _start_download(
        self,
        request: SyscallRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonValue:
        runtime = self.runtime
        process = self.process
        if process is None:
            raise PermissionError("A download starts from running code")
        projection = self.publications.projection
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(self.context_id)
            configuration = await runtime.configurations.configuration_for_held(state)
            policy = await self._file_policy(state)
            registry = runtime.configurations.runtime_for(configuration).registry
            visible = registry.build_context_tool_docs_snapshot(
                configuration
            ).tool_specs
            if not any(
                tool.module == "web" and tool.name == "download" for tool in visible
            ):
                raise PermissionError(
                    "Web download is outside the current tool availability"
                )
            await self._confirm_sources_held()
        arguments = validate_json_object_projection(
            request.arguments, location="CodeRun download"
        )
        # Resolve the executable classes only after admission to the Web tool.
        start_type: type[PreparedDownloadStart] = import_module(
            "perdura.plugins.builtin.web.driver"
        ).PreparedDownloadStart
        destination_type: type[DownloadDestination] = import_module(
            "perdura.plugins.tool.download_files"
        ).DownloadDestination
        start = start_type.from_request(
            arguments,
            context_id=self.context_id,
            origin=origin,
            operation_id=operation_id,
        )
        owner = CodeRunDownload(
            self.context_id,
            operation_id,
            origin,
            projection,
            process,
            runtime.contexts,
            runtime.configurations,
            runtime.coordinator,
            runtime.authorities.commands,
            lambda: runtime.catalog.state,
            runtime.secret_backend,
            runtime.clock,
            runtime.deadline,
            self.security,
        )
        resolved = await owner.resolve_secret_inputs(
            arguments, registry.resolve_tool_secret_inputs("web.download")
        )
        destination = await destination_type.prepare(
            str(projection.shared_root / PRIVATE_DOWNLOADS_ROOT_RELATIVE), owner
        )
        try:
            with bound_secret_arguments(resolved):
                return await self.downloads.start_download(
                    start,
                    destination,
                    files=owner,
                    operations=owner,
                    network=self.network,
                    instance_id=policy.instance_id,
                    run_id=None,
                )
        finally:
            destination.close()

    async def _download_access_held(
        self,
        target_id: OperationId,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
        *,
        resource_kind: str,
        level: PermissionLevel,
    ) -> NativeOperationRecord:
        runtime = self.runtime
        runtime.coordinator.require_held()
        state = await runtime.contexts.current(self.context_id)
        queue = state.code_runs
        claim = queue.running_claim(origin.claim_message_id)
        caller = state.current_operations.get(operation_id)
        if (
            state.record.lifecycle is not ContextLifecycle.OPEN
            or state.record.paused
            or claim is None
            or claim.claim_id != origin.claim_message_id
            or claim.goal_revision != queue.goal_revision.value
            or caller is None
            or caller.origin != origin
            or caller.phase is not OperationPhase.EXECUTING
        ):
            raise PermissionError("Download access requires the active CodeRun")
        target = state.current_operations.get(target_id)
        if target is None:
            target = (await runtime.contexts.snapshot(self.context_id)).operations.get(
                target_id
            )
        if (
            not isinstance(target, NativeOperationRecord)
            or target.context_id != self.context_id
            or target.request.name != "web.download"
            or not isinstance(admission := target.host_admission, WebTransferAdmission)
            or admission.code_run_claim_id is None
            or admission.goal_epoch != state.record.permission_goal_epoch
        ):
            raise PermissionError(
                "Download Handle belongs to another execution authority"
            )

        policy = await self._file_policy(state)
        requirements = (
            PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=policy.instance_id, context_id=self.context_id
                ),
                level=PermissionLevel.READ,
            ),
            PermissionRequirement(
                object=RuntimeResourcePermissionObject(
                    instance_id=policy.instance_id,
                    context_id=self.context_id,
                    resource_kind=resource_kind,
                    resource_identity=str(target_id),
                ),
                level=level,
            ),
        )
        decision = policy.resolve(requirements, ownership=requirements)
        if not decision.permits_effect:
            raise PermissionDeniedError(
                tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                refusal=decision.refusal,
            )
        return target

    async def _read_handle_result(
        self,
        read: CodeHandleRead,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonValue:
        runtime = self.runtime

        async def observe() -> NativeOperationRecord:
            async with runtime.coordinator.hold():
                return await self._download_access_held(
                    read.operation_id,
                    origin,
                    operation_id,
                    resource_kind="operation",
                    level=PermissionLevel.READ,
                )

        subscription = runtime.contexts.subscribe(self.context_id)
        try:
            target = await observe()
            if target.outcome is not None or read.settle_seconds == 0:
                return project_operation_result(target)
            with move_on_after(read.settle_seconds):
                while target.outcome is None:
                    await subscription.receive()
                    target = await observe()
            return project_operation_result(await observe())
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    async def _await_message_reply(
        self,
        anchor: MessageId,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        """Wait for the first reply someone else posts to one message of this Context."""

        runtime = self.runtime
        subscription = runtime.contexts.subscribe(self.context_id)
        try:
            while True:
                async with runtime.coordinator.hold():
                    await runtime.configurations.require_context_access_held(
                        self.context_id
                    )
                    state = await runtime.contexts.current(self.context_id)
                    queue = state.code_runs
                    claim = queue.running_claim(origin.claim_message_id)
                    recorded = state.current_operations.get(operation_id)
                    request = message_by_id(state.communication, anchor)
                    if (
                        claim is None
                        or claim.claim_id != origin.claim_message_id
                        or claim.goal_revision != queue.goal_revision.value
                        or state.record.paused
                        or recorded is None
                        or recorded.origin != origin
                        or recorded.phase is not OperationPhase.EXECUTING
                    ):
                        raise PermissionError("Reply waiting requires a live CodeRun")
                    if request is None and not self._sent_by_this_agent(state, anchor):
                        raise PermissionError(
                            "A reply can be awaited only for a message this Agent "
                            "posted or sent"
                        )
                    first_wait = next(
                        operation
                        for operation in state.current_operations.operations
                        if operation.request == recorded.request
                        and isinstance(operation.origin, CodeRunOperationOrigin)
                        and operation.phase
                        in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
                    )
                    if first_wait.operation_id != operation_id:
                        raise PermissionError(
                            "Other code already awaits the reply to this message"
                        )
                    reply = claimed_answer(state, operation_id)
                    if reply is not None and isinstance(
                        reply.content, TextMessageContent
                    ):
                        return {
                            "message_id": reply.message_id,
                            "text": reply.content.text,
                        }
                await subscription.receive()
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    def _sent_by_this_agent(self, state: ContextState, anchor: MessageId) -> bool:
        """Whether ``anchor`` is a message this Agent sent to an Agent below it."""

        for operation in state.current_operations.operations:
            if operation.request.name != ContextHostOperation.SEND.value:
                continue
            try:
                send = ContextSendRequest.model_validate(operation.request.arguments)
            except ValidationError:
                continue
            if (
                sent_message_id(
                    self.context_id, send.context_id, operation.operation_id
                )
                == anchor
            ):
                return True
        return False

    async def _post_card(
        self,
        operation: InteractionOperation,
        arguments: JsonObject,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> JsonObject:
        """Post one card this Context asks a person on a Channel it belongs to.

        The card belongs to the Context: an answer reaches the code awaiting
        it, or the model as an input when no code awaits it.
        """

        channel_id = ChannelId(required_text(arguments, "channel_id"))
        runtime = self.runtime
        async with runtime.coordinator.hold():
            await runtime.configurations.require_context_access_held(self.context_id)
            state = await runtime.contexts.current(self.context_id)
            claim = state.code_runs.running_claim(origin.claim_message_id)
            if claim is None:
                raise PermissionError("A card requires its current CodeRun")
            if operation is InteractionOperation.REQUEST_APPROVAL:
                intent = InteractionIntent.APPROVAL
                asked = await self._approval_held(
                    state, PermissionApprovalIntent.model_validate(arguments)
                )
                if not isinstance(asked, ApprovalRequest):
                    # The open card already asks this; the call still rests on
                    # the sources it names.
                    await self._confirm_sources_held()
                    return {
                        "request_message_id": str(asked),
                        "interaction_intent": intent.value,
                    }
                card: InteractionRequest = asked
            else:
                card = interaction_request(operation, arguments)
                intent = card.intent
            message_id = await self._post_card_held(
                state,
                card,
                channel_id,
                code_run_id=str(claim.code_run_id),
                operation_id=operation_id,
                deadline=deadline,
            )
        return {
            "request_message_id": str(message_id),
            "interaction_intent": intent.value,
        }

    async def _approval_held(
        self, state: ContextState, asked: PermissionApprovalIntent
    ) -> ApprovalRequest | MessageId:
        """The card for what is still missing, or the open card that asks it all."""

        goal_epoch = state.record.permission_goal_epoch
        requirements = requested_requirements(asked.permissions)
        pending = [
            pending_permission_request(
                state.communication,
                context_id=self.context_id,
                goal_epoch=goal_epoch,
                requirement=requirement,
            )
            for requirement in requirements
        ]
        open_cards = [posted.message_id for posted in pending if posted is not None]
        if pending and len(open_cards) == len(pending):
            return open_cards[0]
        policy = await self._file_policy(state)
        decision = honor_denied_answers(state, policy.resolve(requirements))
        card = approval_card(
            missing_permission(asked.permissions, decision),
            goal_epoch=goal_epoch,
            always_allow=decision.asks,
            scope_options=decision.scope_options,
        )
        if any(is_person_answered_object(item.object) for item in decision.missing):
            # The person answers for each of these, so no answer outlives its use.
            return card.model_copy(update={"allow_task": False, "allow_always": False})
        return card

    async def _post_card_held(
        self,
        state: ContextState,
        card: InteractionRequest,
        channel_id: ChannelId,
        *,
        code_run_id: str,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> MessageId:
        runtime = self.runtime
        sender = context_endpoint_id(self.context_id)
        command_id = CommandId(
            derive_intent_digest("native-code.card", str(operation_id))
        )
        message_id = derive_message_id(command_id, 0)
        communication = state.communication
        self._require_member(state, channel_id)
        if not any(
            resolve_endpoint_authority(member.endpoint.descriptor)
            is MessageAuthority.USER
            for member in members_for_channel(communication, channel_id)
        ):
            raise PermissionError("A card needs a person in the Channel")
        if message_by_id(communication, message_id) is not None:
            return message_id
        targets, members = await self._require_channel_held(
            state, channel_id, PermissionLevel.READ_WRITE
        )
        if not isinstance(card, ApprovalRequest):
            operations = await runtime.im_operations(self.context_id)
            for target in targets:
                provider = target.provider_target
                if (
                    isinstance(provider, ImDeliveryTarget)
                    and provider.provider != DASHBOARD_PLATFORM
                ):
                    operations.require_interaction_supported(
                        endpoint_id=target.endpoint_id,
                        interaction=render_interaction_request(card),
                    )
        await self._confirm_sources_held()
        await runtime.contexts.submit(
            self.context_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=channel_id,
                    sender_endpoint_id=sender,
                    content=InteractionRequestContent(
                        kind=MessageContentKind.INTERACTION_REQUEST,
                        context_id=self.context_id,
                        run_id=None,
                        request=card,
                    ),
                    attachments=(),
                    message_id=message_id,
                    occurred_at=runtime.clock(),
                    reply_to=None,
                    origin=None,
                    code_run_id=code_run_id,
                    delivery_targets=targets,
                    expected_members=members,
                ),
            ),
            deadline=deadline,
        )
        return message_id

    async def _ask_for_folder_held(
        self,
        state: ContextState,
        required: FolderApprovalRequired,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> ContextFolderApprovalPending:
        """The card the waiting code reads: the open one, or one posted now."""

        if required.pending_card is not None:
            return ContextFolderApprovalPending(
                folder_approval_id=required.pending_card
            )
        channel = context_operator_channel(state.communication, self.context_id)
        claim = state.code_runs.running_claim(origin.claim_message_id)
        if channel is None or claim is None:
            raise PermissionError(
                "Opening a workspace in a folder needs a person to approve it, "
                "and no person reads this Agent's conversation"
            )
        # One answer opens one workspace, so the card offers no lasting grant.
        return ContextFolderApprovalPending(
            folder_approval_id=await self._post_card_held(
                state,
                ApprovalRequest(
                    intent=InteractionIntent.APPROVAL,
                    title=required.request.reason,
                    permissions=(required.request,),
                    goal_epoch=state.record.permission_goal_epoch,
                    allow_task=False,
                    allow_always=False,
                ),
                channel.definition.channel_id,
                code_run_id=str(claim.code_run_id),
                operation_id=operation_id,
                deadline=deadline,
            )
        )

    def _own_card(
        self, state: ContextState, query: CodeCardQuery
    ) -> InteractionRequestContent:
        posted = message_by_id(state.communication, query.request_message_id)
        if posted is None or not isinstance(posted.content, InteractionRequestContent):
            raise PermissionError("No card of this Agent has this id")
        content = posted.content
        if content.context_id != self.context_id:
            raise PermissionError("The card belongs to another Agent")
        if content.request.intent is not query.interaction_intent:
            raise ValueError("The card asks a different kind of question")
        return content

    async def _card_state(
        self,
        query: CodeCardQuery,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.snapshot(self.context_id)
            _require_live_code_run_operation(state, origin, operation_id)
            content = self._own_card(state, query)
            owning_run_phase = (
                None if content.run_id is None else state.run(content.run_id).phase
            )
            lifecycle = interaction_request_lifecycle(
                communication=state.communication,
                delivery=state.delivery,
                request_message_id=query.request_message_id,
                owning_run_phase=owning_run_phase,
                owned_without_run=content.run_id is None,
            )
        return {
            "request_message_id": str(query.request_message_id),
            **agent_interaction_request_lifecycle(
                content=content, lifecycle=lifecycle
            ).model_dump(mode="json"),
        }

    async def _await_card_answer(
        self,
        query: CodeCardQuery,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        """Wait for the answer to one card of this Context, then return it.

        The first live CodeRun awaiting the card takes the answer; an answer
        that arrived before is the card's terminal value and returns at once.
        """

        runtime = self.runtime
        subscription = runtime.contexts.subscribe(self.context_id)
        try:
            while True:
                async with runtime.coordinator.hold():
                    await runtime.configurations.require_context_access_held(
                        self.context_id
                    )
                    state = await runtime.contexts.current(self.context_id)
                    _require_live_code_run_operation(state, origin, operation_id)
                    self._own_card(state, query)
                    response = interaction_response_for(
                        state.communication, query.request_message_id
                    )
                    if response is not None:
                        if not isinstance(response.content, InteractionResponseContent):
                            raise ValueError("The card's answer is not a response")
                        return interaction_answer(
                            response_message_id=str(response.message_id),
                            response=response.content.response,
                        )
                await subscription.receive()
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    async def _get_object(
        self,
        request: ObjectGetRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> ResolvedObject:
        """Resolve one id this Agent can name to the Handle type and fields it has."""

        object_id = request.object_id
        if is_short_object_id(object_id, ObjectKind.CODE_RUN):
            raise ValueError(
                "me.get does not return CodeRuns: an r_ id names code the model "
                "runs, which the code tool controls"
            )
        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.snapshot(self.context_id)
            _require_live_code_run_operation(state, origin, operation_id)
            await runtime.configurations.require_context_access_held(self.context_id)
            local = _local_object(state, object_id)
            if local is not None:
                return local
            if not is_short_object_id(object_id) or is_short_object_id(
                object_id, ObjectKind.AGENT
            ):
                try:
                    target = await runtime.contexts.snapshot(ContextId(object_id))
                except LookupError:
                    target = None
                if target is not None:
                    require_context_control_access(
                        await runtime.configurations.lineage_for_held(target),
                        self.context_id,
                        FileAccess.READ_ONLY,
                    )
                    return ResolvedObject(
                        handle_type="AgentHandle",
                        fields={
                            "context_id": object_id,
                            **(
                                {"instructions": target.record.instructions}
                                if target.record.instructions
                                else {}
                            ),
                        },
                    )
        raise LookupError(f"No object this Agent can reach has the id {object_id!r}")

    async def _read_capabilities(
        self,
        request: ContextTargetRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        if request.context_id != self.context_id:
            raise PermissionError("A CodeRun reads only its own Context's capabilities")
        async with self.runtime.coordinator.hold():
            state = await self.runtime.contexts.snapshot(self.context_id)
            _require_live_code_run_operation(state, origin, operation_id)
            await self.runtime.configurations.require_context_access_held(
                self.context_id
            )
            view = await self.capabilities.read_held(state)
        return view.model_dump(mode="json")

    async def _read_context(
        self, origin: CodeRunOperationOrigin, operation_id: OperationId
    ) -> JsonObject:
        """The four lists this CodeRun's ``me.context`` starts from."""

        runtime = self.runtime
        # Empty for any Context but Personal: only it has Workspaces below it.
        workspaces = await workspace_readings(runtime, self.context_id)
        async with runtime.coordinator.hold():
            state = await runtime.contexts.snapshot(self.context_id)
            _require_live_code_run_operation(state, origin, operation_id)
            submission = state.code_runs.running_submission(origin.claim_message_id)
            inference = None if submission is None else submission.inference_origin
            maintenance_run = (
                inference.run_id
                if submission is not None
                and submission.maintenance
                and inference is not None
                else None
            )
            view = context_view(
                state,
                maintenance_run=maintenance_run,
                now=runtime.clock(),
                workspaces=workspaces,
            )
            return validate_json_object_projection(
                view.reading(), location="me.context"
            )

    async def _request_maintenance(
        self,
        reason: str,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> JsonObject:
        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.snapshot(self.context_id)
            _require_live_code_run_operation(state, origin, operation_id)
        request_id = MessageId(
            derive_intent_digest("context.maintenance.request", str(operation_id))
        )
        await request_maintenance(
            runtime.contexts,
            context_id=self.context_id,
            request_id=request_id,
            reason=reason,
            occurred_at=runtime.clock(),
            deadline=deadline,
        )
        return {"requested": True, "reason": reason.strip()}

    async def _read_agent_history(
        self,
        request: ContextHistoryRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.snapshot(self.context_id)
            _require_live_code_run_operation(state, origin, operation_id)
            await runtime.configurations.require_context_access_held(self.context_id)
            target = (
                state
                if request.context_id == self.context_id
                else await runtime.contexts.snapshot(request.context_id)
            )
            require_context_control_access(
                await runtime.configurations.lineage_for_held(target),
                self.context_id,
                FileAccess.READ_ONLY,
            )
            configuration = await runtime.configurations.configuration_for_held(state)
            registry = runtime.configurations.runtime_for(configuration).registry
            availability = registry.resolve_syscall_availability(
                ContextHostOperation.HISTORY.value
            )
            if availability is None or not availability.allows(
                configuration.layer,
                caller=self.context_id,
                arguments=request.model_dump(mode="json", exclude_unset=True),
            ):
                raise PermissionError(
                    "Agent history is unavailable to this caller and target"
                )
            policy = await self._file_policy(state)
            requirement = PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=policy.instance_id, context_id=request.context_id
                ),
                level=PermissionLevel.READ,
            )
            owned = (
                request.context_id == self.context_id
                or target.record.parent_context_id == self.context_id
            )
            decision = policy.resolve(
                (requirement,), ownership=(requirement,) if owned else ()
            )
            if decision.denied:
                raise PermissionDeniedError(
                    decision.denied,
                    writable_roots_only=decision.writable_roots_only,
                    refusal=decision.refusal,
                )
            page = await context_execution_history(
                runtime.contexts,
                target,
                limit=request.limit,
                step_seq=request.step_seq,
                before=request.before,
                work_item_id=request.work_item_id,
                refs=request.refs,
            )
            return page.response(request.context_id)

    async def _register_event_code(
        self,
        registration: EventRegisterRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> JsonObject:
        source = registration.source
        if not isinstance(
            source, (*_TIMER_SOURCES, WorkItemEventSource, MessageEventSource)
        ):
            raise OperationRefused(
                "Code here subscribes to timer, WorkItem and message sources; a "
                "file or webhook source is not watched for it, so nothing was "
                "subscribed.",
                details={"source": source.kind.value},
            )
        action = registration.action
        if action is not None:
            parsed = parse_agent_code(action.code)
            if (
                parsed.error is not None
                or parsed.tree is None
                or not any(
                    isinstance(node, ast.AsyncFunctionDef) and node.name == action.name
                    for node in parsed.tree.body
                )
            ):
                raise ValueError(
                    parsed.error
                    or "An event action must be the definition of its async function"
                )
        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(self.context_id)
            active = state.code_runs.running_claim(origin.claim_message_id)
            if (
                state.record.lifecycle is not ContextLifecycle.OPEN
                or state.record.paused
                or active is None
                or active.claim_id != origin.claim_message_id
                or active.goal_revision != state.code_runs.goal_revision.value
            ):
                raise PermissionError(
                    "Event registration requires a live CodeRun claim"
                )
            refuse_personal_source(state.record.layer, source)
            await self._require_subscription_access_held(
                state, PermissionLevel.READ_WRITE
            )
            if isinstance(source, WorkItemEventSource):
                item = state.work.get(source.work_item_id)
                if item is None or item.phase.is_terminal:
                    raise ValueError(
                        "The WorkItem event requires a live local WorkItem"
                    )
            running = state.code_runs.running_submission(origin.claim_message_id)
            occurred_at = runtime.clock()
            if isinstance(source, _TIMER_SOURCES):
                first_event_timer_due(source, occurred_at)
            subscription = EventSubscription(
                subscription_id=registered_subscription_id(str(operation_id)),
                owner_context_id=self.context_id,
                registered_by_run_id=None
                if running is None
                else submitting_request(state, running),
                source=source,
                filesystem_source=None,
                action=action,
                notify=registration.notify,
                origin=EventSubscriptionOrigin.AGENT,
                name=registration.name,
            )
            command_id = CommandId(
                derive_intent_digest("native-code.register-timer", str(operation_id))
            )
            await self._confirm_sources_held()
            await runtime.contexts.submit(
                self.context_id,
                Command(
                    command_id=command_id,
                    name=REGISTER_EVENT_SUBSCRIPTION,
                    data=RegisterEventSubscription(
                        subscription=subscription,
                        event_message_id=derive_message_id(command_id, 0),
                        schedule_message_id=(
                            derive_message_id(command_id, 1)
                            if isinstance(source, _TIMER_SOURCES)
                            else None
                        ),
                        code_goal_revision=active.goal_revision,
                        occurred_at=occurred_at,
                    ),
                ),
                deadline=deadline,
            )
            return subscription_row(subscription)

    async def _require_subscription_access_held(
        self, state: ContextState, level: PermissionLevel
    ) -> None:
        policy = await self._file_policy(state)
        requirement = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=policy.instance_id, context_id=self.context_id
            ),
            level=level,
        )
        decision = policy.resolve((requirement,), ownership=(requirement,))
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )

    async def _control_subscription(
        self,
        operation: EventOperation,
        arguments: object,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> JsonValue:
        """List, cancel or resume this Context's subscriptions from a CodeRun."""

        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(self.context_id)
            if state.code_runs.running_claim(origin.claim_message_id) is None:
                raise PermissionError("A subscription call requires its live CodeRun")
            await self._require_subscription_access_held(
                state,
                PermissionLevel.READ
                if operation is EventOperation.LIST
                else PermissionLevel.READ_WRITE,
            )
            if operation is EventOperation.LIST:
                return [
                    subscription_list_row(record)
                    for record in state.events.subscriptions
                    if record.subscription.owner_context_id == self.context_id
                ]
            command_id = CommandId(
                derive_intent_digest(
                    "native-code.subscription-control", str(operation_id)
                )
            )
            occurred_at = runtime.clock()
            if operation is EventOperation.CANCEL:
                cancel = EventCancelRequest.model_validate(arguments)
                record = self._owned_subscription(state, cancel.subscription_id)
                if record.subscription.origin is EventSubscriptionOrigin.RUNTIME:
                    raise RuntimeSubscriptionNotCancellable(cancel.subscription_id)
                if record.status not in {
                    EventSubscriptionStatus.ACTIVE,
                    EventSubscriptionStatus.PAUSED,
                }:
                    return {
                        "subscription_id": str(cancel.subscription_id),
                        "cancelled": False,
                    }
                command = Command(
                    command_id=command_id,
                    name=CANCEL_EVENT_SUBSCRIPTION,
                    data=CancelEventSubscription(
                        subscription_id=cancel.subscription_id,
                        event_message_id=derive_message_id(command_id, 0),
                        schedule_message_id=derive_message_id(command_id, 1),
                        occurred_at=occurred_at,
                    ),
                )
                await self._confirm_sources_held()
                await runtime.contexts.submit(
                    self.context_id, command, deadline=deadline
                )
                return {"subscription_id": str(cancel.subscription_id)}
            resume = EventResumeRequest.model_validate(arguments)
            record = self._owned_subscription(state, resume.subscription_id)
            if record.status is not EventSubscriptionStatus.PAUSED:
                raise OperationRefused(
                    "Only a paused subscription resumes, and this one is not "
                    "paused, so nothing changed.",
                    details={
                        "subscription_id": str(resume.subscription_id),
                        "status": record.status.value,
                    },
                )
            source = record.subscription.source
            has_next = isinstance(source, _TIMER_SOURCES) and (
                resumed_timer_due(
                    source,
                    record.fire_count,
                    state.schedules,
                    resume.subscription_id,
                    occurred_at,
                )
                is not None
            )
            await self._confirm_sources_held()
            await runtime.contexts.submit(
                self.context_id,
                Command(
                    command_id=command_id,
                    name=RESUME_EVENT_SUBSCRIPTION,
                    data=ResumeEventSubscription(
                        subscription_id=resume.subscription_id,
                        event_message_id=derive_message_id(command_id, 0),
                        schedule_message_id=(
                            derive_message_id(command_id, 1) if has_next else None
                        ),
                        occurred_at=occurred_at,
                    ),
                ),
                deadline=deadline,
            )
            current = await runtime.contexts.current(self.context_id)
            return {
                "subscription_id": str(resume.subscription_id),
                "status": current.events.require(resume.subscription_id).status.value,
            }

    def _owned_subscription(
        self, state: ContextState, subscription_id: SubscriptionId
    ) -> EventSubscriptionRecord:
        record = state.events.get(subscription_id)
        if record is None or record.subscription.owner_context_id != self.context_id:
            raise EventSubscriptionNotOwned(subscription_id)
        return record

    async def _mutate_work_item(
        self,
        request: SyscallRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
        deadline: LocalDeadline,
    ) -> JsonObject:
        runtime = self.runtime
        if request.name == CANCEL_WORK:
            cancel = WorkCancelRequest.model_validate(request.arguments)
            if cancel.context_id != self.context_id:
                # A WorkItem this Agent delegated: ask its owner to stop it.
                item = await self.conversations.request_cancel_from_code(
                    self.context_id,
                    cancel.context_id,
                    cancel.work_item_id,
                    operation_id=operation_id,
                    reason=cancel.note,
                    occurred_at=runtime.clock(),
                )
                return {
                    **_work_item_value(item),
                    "active_subscriptions": [],
                }
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(self.context_id)
            queue = state.code_runs
            claim = queue.running_claim(origin.claim_message_id)
            running = queue.running_submission(origin.claim_message_id)
            if (
                state.record.lifecycle is not ContextLifecycle.OPEN
                or state.record.paused
                or claim is None
                or running is None
                or claim.claim_id != origin.claim_message_id
                or claim.goal_revision != queue.goal_revision.value
                or state.operations.require(operation_id).origin != origin
            ):
                raise PermissionError("WorkItem writes require a live CodeRun claim")
            policy = await self._file_policy(state)
            write = PermissionRequirement(
                object=ContextPermissionObject(
                    instance_id=policy.instance_id, context_id=self.context_id
                ),
                level=PermissionLevel.READ_WRITE,
            )
            decision = policy.resolve((write,), ownership=(write,))
            if decision.denied:
                raise PermissionDeniedError(
                    decision.denied,
                    writable_roots_only=decision.writable_roots_only,
                    refusal=decision.refusal,
                )
            command_id = CommandId(
                derive_intent_digest("native-code.work-item", str(operation_id))
            )
            message_id = derive_message_id(command_id, 0)
            at = runtime.clock()
            data: (
                CreateWorkItem
                | StartWorkItem
                | UpdateWorkItem
                | CompleteWorkItem
                | CancelWorkItem
            )
            if request.name == "work.create":
                creation = WorkCreationRequest.model_validate(request.arguments)
                refs = tuple(dict.fromkeys(creation.initial_refs))
                for ref in refs:
                    if await runtime.contexts.get_message(self.context_id, ref) is None:
                        raise PermissionError(
                            "WorkItem citation does not belong to this Context"
                        )
                name = CREATE_WORK
                data = CreateWorkItem(
                    work_item_id=_created_work_item_id(state.work, str(operation_id)),
                    context_id=self.context_id,
                    goal=creation.goal,
                    done_when=validate_claim(creation.done_when),
                    initial_refs=refs,
                    origin=WorkItemOrigin.AGENT,
                    message_id=message_id,
                    occurred_at=at,
                )
            else:
                target = (
                    WorkSettlementRequest.model_validate(request.arguments)
                    if request.name == COMPLETE_WORK
                    else WorkUpdateRequest.model_validate(request.arguments)
                    if request.name == UPDATE_WORK
                    else WorkCancelRequest.model_validate(request.arguments)
                    if request.name == CANCEL_WORK
                    else WorkCompletionRequest.model_validate(request.arguments)
                )
                if (
                    target.context_id != self.context_id
                    or state.work.get(target.work_item_id) is None
                ):
                    raise PermissionError("WorkItem is unavailable in this Context")
                if isinstance(target, WorkSettlementRequest):
                    if target.files:
                        # Registering the files is already an effect.
                        await self._confirm_sources_held()
                    name = COMPLETE_WORK
                    data = CompleteWorkItem(
                        work_item_id=target.work_item_id,
                        title=target.title,
                        files=await self._publication_files(
                            target.files, policy, command_id, at
                        ),
                        returned=target.result,
                        sources=() if self.basis is None else self.basis.versions,
                        message_id=message_id,
                        occurred_at=at,
                    )
                elif isinstance(target, WorkCancelRequest):
                    name = CANCEL_WORK
                    data = CancelWorkItem(
                        work_item_id=target.work_item_id,
                        reason=WorkCancellationReason.REQUESTED,
                        result=target.result,
                        note=target.note,
                        message_id=message_id,
                        occurred_at=at,
                    )
                elif isinstance(target, WorkUpdateRequest):
                    wait = (
                        None
                        if target.waiting_for is None
                        else work_wait_for(state, target.waiting_for)
                    )
                    if target.waiting_for is not None and wait is None:
                        raise ValueError(
                            "waiting_for names nothing this Agent holds: pass a "
                            "card, a sent message, an Operation, a WorkItem or its id"
                        )
                    if wait is not None and work_wait_ended(state, wait):
                        # What it would wait for has already ended: no wait.
                        wait = None
                        if (
                            target.goal is None
                            and target.done_when is None
                            and target.progress is None
                        ):
                            return project_work_item_handle_data(
                                state.work,
                                target.work_item_id,
                                user_timezone=None,
                                ref_locations={},
                                results=state.results,
                            )
                    name = UPDATE_WORK
                    data = UpdateWorkItem(
                        work_item_id=target.work_item_id,
                        goal=target.goal,
                        done_when=validate_claim(target.done_when),
                        waiting_for=wait,
                        progress=target.progress,
                        message_id=message_id,
                        occurred_at=at,
                    )
                else:
                    name = START_WORK
                    data = StartWorkItem(
                        work_item_id=target.work_item_id,
                        message_id=message_id,
                        occurred_at=at,
                    )
            await self._confirm_sources_held()
            await runtime.contexts.submit(
                self.context_id,
                Command(command_id=command_id, name=name, data=data),
                deadline=deadline,
            )
            current = await runtime.contexts.current(self.context_id)
            return {
                **project_work_item_handle_data(
                    current.work,
                    data.work_item_id,
                    user_timezone=None,
                    ref_locations={},
                    results=current.results,
                ),
                "active_subscriptions": [
                    row.model_dump(mode="json")
                    for row in active_agent_subscriptions(current)
                ],
            }

    async def _publication_files(
        self,
        paths: tuple[str, ...],
        policy: CurrentFilePolicy,
        command_id: CommandId,
        at: OccurredAt,
    ) -> tuple[PublicationFile, ...]:
        # Check and freeze every source before registering any file from this call.
        prepared = {}
        for path in dict.fromkeys(paths):
            source = await to_thread.run_sync(self.publications.read, path, policy)
            prepared.setdefault(source.canonical_path, source)
        files = []
        resources = self.runtime.authorities.resources(self.context_id)
        for key, source in prepared.items():
            resource_id = await resources.register(
                idempotency_key=IdempotencyKey(
                    derive_intent_digest(
                        "native-code.work-publication", str(command_id), key
                    )
                ),
                data=source.content,
                media_type=source.media_type,
                occurred_at=at,
            )
            files.append(
                PublicationFile(
                    path=key,
                    resource=SubmittedResource(
                        resource_id=resource_id,
                        name=source.name,
                        location=source.location,
                    ),
                )
            )
        return tuple(files)

    async def _await_work_completion(
        self,
        request: WorkCompletionRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        """Wait for one WorkItem to end and return how it ended.

        A WorkItem this Agent delegated ends for it when the result reached its
        own ledger; the wait then takes that input, so it wakes nobody. Any
        other WorkItem is read from its owner's log.
        """

        runtime = self.runtime
        subscription = runtime.contexts.subscribe_changes()
        cursor: LogPosition | None = None
        try:
            while True:
                async with runtime.coordinator.hold():
                    source = await runtime.contexts.current(self.context_id)
                    claim = source.code_runs.running_claim(origin.claim_message_id)
                    operation = source.current_operations.get(operation_id)
                    if (
                        source.record.lifecycle is not ContextLifecycle.OPEN
                        or source.record.paused
                        or claim is None
                        or claim.claim_id != origin.claim_message_id
                        or claim.goal_revision != source.code_runs.goal_revision.value
                        or operation is None
                        or operation.origin != origin
                        or operation.phase is not OperationPhase.EXECUTING
                    ):
                        raise PermissionError(
                            "WorkItem waiting requires a live CodeRun claim"
                        )
                    source_policy = await self._file_policy(source)
                    try:
                        target = (
                            source
                            if request.context_id == self.context_id
                            else await runtime.contexts.current(request.context_id)
                        )
                    except ContextNotFoundError:
                        raise PermissionError(
                            "WorkItem is unavailable in this Context"
                        ) from None
                    policy = (
                        source_policy
                        if target is source
                        else await runtime.configurations.runtime_file_policy(target)
                    )
                    item = target.work.get(request.work_item_id)
                    if item is None or item.context_id != request.context_id:
                        raise PermissionError("WorkItem is unavailable in this Context")
                    delegated = (
                        None
                        if target is source or item.delegation is None
                        else source.delegation(item.delegation.delegation_id)
                    )
                    if delegated is None:
                        require_context_control_access(
                            policy.lineage, self.context_id, FileAccess.READ_ONLY
                        )
                    read = PermissionRequirement(
                        object=ContextPermissionObject(
                            instance_id=policy.instance_id,
                            context_id=request.context_id,
                        ),
                        level=PermissionLevel.READ,
                    )
                    decision = policy.resolve((read,), ownership=(read,))
                    if not decision.permits_effect:
                        raise PermissionDeniedError(
                            tuple(dict.fromkeys((*decision.denied, *decision.missing))),
                            writable_roots_only=decision.writable_roots_only,
                            refusal=decision.refusal,
                        )
                    relevant = frozenset(
                        node.context_id
                        for lineage in (source_policy.lineage, policy.lineage)
                        for node in lineage.nodes
                    )
                    if delegated is not None:
                        if delegated.outcome is not None and item.phase.is_terminal:
                            return {
                                **_delegated_item_value(target, item),
                                **delegation_result(item),
                                **_settled_input(source, delegated.delegation_id),
                            }
                    else:
                        if cursor is None:
                            if target is source:
                                request_fact = await runtime.contexts.get_message(
                                    self.context_id, operation.request_message_id
                                )
                                if request_fact is None:
                                    raise PermissionError(
                                        "WorkItem wait has no committed request"
                                    )
                                cursor = request_fact[0]
                            else:
                                cursor = target.log_position
                        page = await runtime.contexts.read_after(
                            request.context_id, cursor, limit=64
                        )
                        for _, _, message in page:
                            fact = message.data
                            if (
                                isinstance(fact, (WorkCompleted, WorkCancelled))
                                and fact.work_item_id == item.work_item_id
                            ):
                                return {
                                    **project_work_terminal_fact(
                                        target.work, message, target.results
                                    ),
                                    **terminal_result(fact),
                                }
                        if page:
                            cursor = page[-1][0]
                        if len(page) == 64:
                            continue
                        if item.phase.is_terminal:
                            return {
                                **project_work_item_handle_data(
                                    target.work,
                                    item.work_item_id,
                                    user_timezone=None,
                                    ref_locations={},
                                    results=target.results,
                                ),
                                **delegation_result(item),
                            }
                while True:
                    changes = await subscription.receive()
                    if changes.unscoped or not relevant.isdisjoint(changes.contexts):
                        break
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    async def build_context(self, **_operation: object) -> Never:
        raise PermissionError("CodeRun has no Step hook context")

    async def dispatch_unrecorded(
        self, request: SyscallRequest, **_operation: object
    ) -> Never:
        raise PermissionError(
            f"CodeRun effects require a committed operation: {request.name}"
        )


class _ResidentCodeRuns:
    """The CodeRuns of one resident process, each committing at its settlement.

    Settlements commit one at a time: each publishes the namespace as it is
    now and names the generation it follows, then commits the settlement
    before the next one publishes.
    """

    def __init__(
        self,
        execute: ResidentCodeRunExecutor,
        process: SandboxProcess,
        publication: NamespacePublication,
        contexts: ContextSupervisor,
        owner: ContextId,
        value_limit: int,
    ) -> None:
        self._value_limit = value_limit
        self._execute = execute
        self._process = process
        self._publication = publication
        self._contexts = contexts
        self._owner = owner
        self._commit = Lock()

    async def __call__(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        settle: SettleCodeRunCallback,
    ) -> CodeRunSettlement:
        origin = submission.inference_origin
        with get_tracer().start_as_current_span(
            "code_run",
            attributes={
                "perdura.context_id": str(self._owner),
                "perdura.code_run_id": str(claim.code_run_id),
                **({} if origin is None else {"perdura.run_id": str(origin.run_id)}),
            },
        ):
            settlement = await self._execute(submission, claim)
        namespace = None
        async with self._commit:
            # A cancelled CodeRun was stopped because its authority, goal or
            # operator said so; what it bound is not committed. Maintenance
            # code curates the context and binds nothing for the Agent.
            if not submission.maintenance and settlement.outcome not in {
                CodeRunOutcome.INTERRUPTED,
                CodeRunOutcome.CANCELLED,
            }:
                current = await self._contexts.current(self._owner)
                command_id = code_run_settlement_command_id(claim.claim_id)
                reference, _ = await self._publication.publish(
                    self._process.dump_current_task_namespace,
                    owner=NamespaceCodeRunOwner(claim_id=claim.claim_id),
                    command_id=command_id,
                    terminal_message_id=derive_message_id(command_id, 0),
                )
                settlement = settlement.model_copy(
                    update={
                        "namespace_commit": NamespaceGenerationCommit(
                            generation=reference, predecessor=current.namespace_head
                        )
                    }
                )
                namespace = await self._process.observe_data_plane_namespace(
                    value_limit=self._value_limit
                )
            await settle(settlement, namespace=namespace)
        return settlement

    async def cancel(self, claim: CodeRunClaim) -> None:
        await self._process.cancel_code(str(claim.claim_id))

    def stop_points(self) -> dict[str, CodeRunStopPoint]:
        return self._process.code_run_positions()


@dataclass(frozen=True)
class ContextCodeRuntimeFactory:
    runtime: ContextPythonRuntimeFactory
    conversations: ContextConversationDispatcher
    capabilities: ContextCapabilitiesQuery
    creation: ContextAgentCreation
    downloads: CodeRunDownloads

    async def workspace_routes(
        self, personal_id: ContextId
    ) -> tuple[WorkspaceReading, ...]:
        return await workspace_readings(self.runtime, personal_id)

    async def changed_sources(self, state: ContextState) -> tuple[ChangedSource, ...]:
        """The sources behind this Context's entries that changed since."""

        return await changed_context_sources(self.runtime, state)

    async def continue_calls(self, context_id: ContextId) -> None:
        """Finish the calls a person decided on after their code had ended.

        Each call goes on once under the flags of the request whose code made
        it, and meets every check of its effect again. No process is started:
        the Host reads what the call names.
        """

        runtime = self.runtime
        state = await runtime.contexts.snapshot(context_id)
        waiting = tuple(
            operation
            for operation in calls_left_by_code(state)
            if approval_verdict(state, operation) is not AuthorizationVerdict.PENDING
            or not resume_allowed(state, operation)
        )
        if not waiting:
            return
        files = await host_context_files(runtime, context_id)
        values = FilesystemPythonValueRepository(
            context_store_root(runtime.instance_root, context_id)
        )
        registry = runtime.configurations.runtime_for(
            runtime.configurations.resident_configuration(context_id)
        ).registry
        downloads = await self.downloads.open_context(context_id)
        for operation in waiting:
            await self._dispatcher(
                ContextCodeEffects(
                    runtime,
                    context_id,
                    files,
                    self.conversations,
                    downloads,
                    files.network,
                    self.capabilities,
                    self.creation,
                    self._call_operations(
                        context_id,
                        files.projection,
                        files.compiled.profile,
                        files.user_timezone,
                    ),
                    None,
                ),
                registry,
                values,
            ).continue_pre_effect_authorization(operation.operation_id)

    def _dispatcher(
        self,
        effects: ContextCodeEffects,
        registry: PluginRegistry,
        values: FilesystemPythonValueRepository,
    ) -> RecordedSandboxSyscallDispatcher:
        """The recorded calls of this Context's code, whether or not it still runs."""

        runtime = self.runtime
        return RecordedSandboxSyscallDispatcher(
            approval_grants=runtime.approval_grants,
            context_id=effects.context_id,
            run_id=None,
            access=runtime.contexts,
            executor=effects,
            argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
            visible_tool_owner=lambda tool_name: (
                registry.resolve_visible_tool_result_owner(tool_name)
            ),
            result_authority=registry.resolve_callable_result_authority,
            hook_registry=RuntimeHookRegistry(),
            clock=runtime.clock,
            origin_resolver=step_operation_origin,
            value_repository=values,
        )

    def _call_operations(
        self,
        owner: ContextId,
        filesystem: ContextFilesystemProjection,
        profile: SandboxProfile,
        user_timezone: str | None,
    ) -> CodeCallOperations:
        runtime = self.runtime

        async def call_operations(
            operation_id: OperationId, origin: CodeRunOperationOrigin
        ) -> RunOwnedOperationExecutor:
            state = await runtime.contexts.snapshot(owner)
            return CodeRunOperations(
                factory=runtime.operations(
                    im=await runtime.im_operations(owner),
                    im_admission=CodeRunIMAdmission(),
                    activation=None,
                ),
                context_id=owner,
                security=code_call_security(
                    state, state.operations.require(operation_id)
                ),
                instance_root=runtime.instance_root,
                filesystem=filesystem,
                sandbox_profile=profile,
                user_timezone=user_timezone,
            )(operation_id, origin)

        return call_operations

    @asynccontextmanager
    async def __call__(
        self, first_submission: CodeRunSubmission, *, file_policy: CurrentFilePolicy
    ) -> AsyncIterator[ExecuteCodeRun]:
        runtime = self.runtime
        owner = first_submission.context_id
        root = runtime.instance_root
        runtime_root = context_runtime_root(root, owner)
        artifacts = context_runtime_artifacts_root(root, owner)
        environment = context_environment_root(root, owner)
        media = context_media_inputs_root(root, owner)
        async with runtime.coordinator.hold():
            state = await runtime.contexts.current(owner)
            security = code_run_security(state, first_submission)
            policy = with_run_security(
                await runtime.configurations.runtime_file_policy(state), security
            )
            if policy != file_policy:
                raise PermissionError(
                    "Context file authority changed before CodeRun startup"
                )
            configuration = await runtime.configurations.configuration_for_held(state)
            filesystem = runtime.authorities.filesystems.context_projection_held(
                configuration
            )
            runtime.authorities.filesystems.provision_context_directories_held(
                filesystem, configuration.workspace_id
            )
            boundary = resolve_boundary_for_mode(
                runtime.process_boundary, policy.lineage.sandbox
            )
            bwrap = (
                boundary.kind is ProcessBoundaryKind.BWRAP
                and not boundary.isolation_released
            )

            def profile(
                ipc_root: Path | None, applied: CurrentFilePolicy = policy
            ) -> CompiledRunSandboxProfile:
                return runtime.profile.compile_for_owner(
                    policy=applied,
                    configuration=configuration,
                    projection=filesystem,
                    runtime_root=runtime_root,
                    environment_root=environment,
                    media_inputs_root=media,
                    constructor_private_tmp=bwrap,
                    runtime_ipc_root=ipc_root,
                    isolation_released=boundary.isolation_released,
                    publication_only=False,
                    constructs_process_home=bwrap,
                )

            compiled = profile(None)
            dotenv = capture_startup_task_dotenv(
                policy=policy, filesystem=filesystem, storage_profile=compiled.profile
            )
            selected = runtime.configurations.runtime_for(configuration)
            registry = selected.registry
            tools = registry.build_context_tool_docs_snapshot(configuration).tool_specs
            modules = registry.build_module_specs_for(
                link_map_for_tools(code_run_tools(tools))
            )
            for directory in (artifacts, media, runtime_root / "package-cache"):
                make_directories(directory)

        await runtime.environment.ensure(
            runtime_root=environment,
            shared_dir=filesystem.shared_root,
            context_id=owner,
        )
        process = SandboxProcess(
            SandboxLaunchConfig(
                task_dotenv=dotenv,
                environment_root=environment,
                runtime_artifacts_root=artifacts,
                media_inputs_root=media,
                workdir=filesystem.workdir,
                private_root=filesystem.shared_root,
                security_config=runtime.security,
                runtime_identity=f"code-{token_hex(16)}",
                zmq_hub=runtime.zmq,
                host_environment=runtime.host_environment,
                context_id=owner,
                run_id=None,
                builtin_module_specs=tuple(modules),
                handle_classes=registry.handle_classes,
                storage_available=runtime.storage_available,
                shared_blob_owners_root=instance_shared_blob_owners_root(root),
                python_runtime_source=runtime.environment.require_python_runtime_source,
                silence_timeout=runtime.security.sandbox_silence_timeout,
                high_water_mark=runtime.security.sandbox_zmq_hwm,
                sandbox_ctx_setter_spec={
                    "module": "perdura.abi.execution.current_context",
                    "callable": "set_sandbox_ctx",
                },
                timezone_name=configuration.settings.user_timezone,
                sandbox_profile=compiled.profile,
                process_boundary=boundary,
                process_registry=runtime.process_registry,
                process_home_registry=runtime.process_home_registry,
                filesystem_sources=compiled.sources,
                filesystem_views=runtime.authorities.filesystem_views,
                filesystem_ownership=compiled.ownership,
                filesystem_bindings=compiled.bindings,
                runtime_ipc_profile=profile,
            )
        )
        values = FilesystemPythonValueRepository(context_store_root(root, owner))
        process.bind_python_value_repository(values)
        downloads = await self.downloads.open_context(owner)
        network = context_task_network(
            runtime,
            policy=file_policy,
            filesystem=filesystem,
            boundary=boundary,
            dotenv=dotenv,
        )

        process.set_syscall_handler(
            self._dispatcher(
                ContextCodeEffects(
                    runtime,
                    owner,
                    ManagedPublicationFileSource(process, filesystem),
                    self.conversations,
                    downloads,
                    network,
                    self.capabilities,
                    self.creation,
                    self._call_operations(
                        owner,
                        filesystem,
                        compiled.profile,
                        configuration.settings.user_timezone,
                    ),
                    process,
                ),
                registry,
                values,
            )
        )
        try:
            await process.start()
            # Both execution modes restore from the Context's committed lineage.
            state = await runtime.contexts.snapshot(owner)
            lineage = namespace_lineage(
                state, runtime.bootstrap.runtime.residency.namespace_generation_keep
            )
            store = FilesystemNamespaceGenerationStore(root)
            publication = NamespacePublication(store, owner)
            if lineage:
                stored = await read_latest_namespace_generation(store, owner, lineage)
                if stored is None:
                    raise RuntimeError("No committed Context namespace could be read")
                publication.continue_from(stored)
                generation = decode_generation(stored.payload)
                recovery = await plan_handle_recovery(
                    generation.handle_bindings,
                    handle_classes=registry.handle_classes,
                    authorities=recorded_handle_authorities(
                        runtime.contexts,
                        owner,
                        user_timezone=configuration.settings.user_timezone,
                    ),
                    resource_authority_index=selected.resource_authority_index,
                    context_id=owner,
                    chain=contribution_owner_chain(
                        context_lineage=tuple(
                            node.context_id for node in policy.lineage.nodes
                        )
                    ),
                )
                await process.restore_current_task_namespace(
                    encode_namespace_restore(generation, handles=recovery.handles)
                )
            user_timezone = configuration.settings.user_timezone

            async def context_binding() -> CodeRunContextBinding:
                return code_run_context_binding(
                    await runtime.contexts.snapshot(owner),
                    workspace=filesystem.workdir,
                    agentdir=filesystem.shared_root,
                    userdir=filesystem.user_root,
                    user_timezone=user_timezone,
                )

            async def file_limit(
                submission: CodeRunSubmission,
            ) -> CodeRunFileLimit | None:
                """What this code may reach when the process may reach more."""

                async with runtime.coordinator.hold():
                    state = await runtime.contexts.current(owner)
                    current = await runtime.configurations.runtime_file_policy(state)
                    flags = code_run_security(state, submission)
                    reason = limit_sentence(state, submission.code_run_id)
                    if reason is None and not narrower_sandbox(
                        flags, security, instance=instance_flags(current)
                    ):
                        return None
                    narrowed = with_run_security(current, flags)
                    released = resolve_boundary_for_mode(
                        runtime.process_boundary, narrowed.lineage.sandbox
                    ).isolation_released
                    if released:
                        return None
                    return CodeRunFileLimit(
                        profile=profile(None, narrowed).profile,
                        reason=reason
                        or "This code has the narrower permissions of its request.",
                    )

            yield _ResidentCodeRuns(
                ResidentCodeRunExecutor(
                    owner, process, values, runtime.clock, context_binding, file_limit
                ),
                process,
                publication,
                runtime.contexts,
                owner,
                runtime.security.max_var_value_len,
            )
        finally:
            with CancelScope(shield=True):
                await process.aclose()
