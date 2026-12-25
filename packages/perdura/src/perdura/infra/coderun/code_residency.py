"""Open the independent Context Python residency with the Host's sandbox policy."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from os.path import normpath
from pathlib import Path
from secrets import token_hex
from typing import Protocol

from anyio import CancelScope, Lock, to_thread
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    ContextSendRequest,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.effect_deadline import (
    bind_effect_barrier,
)
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.process_boundary import ProcessBoundaryKind
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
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
from perdura.abi.execution.work_operations import (
    WorkCancelRequest as DelegatedCancelRequest,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import SubscriptionId
from perdura.abi.plugin.filesystem import ArtifactCopyScope
from perdura.abi.plugin.interaction_protocol import (
    INTERACTION_REQUEST_HANDLE_TYPES,
)
from perdura.abi.plugin.ownership import contribution_owner_chain
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.sandbox_bindings import ToolClassSpec
from perdura.abi.resource_attachment import ResourceAttachment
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
    ContextAccessDenied,
    ContextLineageNotOpen,
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
    require_context_control_access,
)
from perdura.app.context_capabilities import ContextCapabilitiesQuery
from perdura.app.context_conversation_dispatch import (
    ContextConversationDispatcher,
    sent_message_id,
)
from perdura.app.context_delegation import (
    OWNER_CLOSED_REASON,
    Attach,
    terminal_result,
)
from perdura.app.context_maintenance import request_maintenance
from perdura.app.context_runtime_queries import ContextRuntimeView
from perdura.app.plugin_host.code_run_tool_surface import (
    code_run_tool_docs,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import (
    project_context_runtime_config,
)
from perdura.app.plugin_host.tool_links import link_map_for_tools
from perdura.app.work_result_files import SubmissionFile
from perdura.infra.coderun.context_operations import (
    CodeContextOperations,
    require_available_to_code,
)
from perdura.infra.coderun.host_services import CodeHostServices
from perdura.infra.coderun.kernel_context import code_run_kernel_context
from perdura.infra.coderun.source_checks import (
    call_network,
    changed_context_sources,
    context_task_network,
    host_context_files,
)
from perdura.infra.inbox.scheduler import (
    CodeRunHandleWork,
    ExecuteCodeRun,
    SettleCodeRunCallback,
)
from perdura.infra.persistence.context.layout import (
    context_environment_root,
    context_media_inputs_root,
    context_runtime_artifacts_root,
    context_runtime_cache_key,
    context_runtime_root,
    context_store_root,
    core_dump_root,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_shared_blob_owners_root,
)
from perdura.infra.plugin.artifact_materializer import (
    PinnedPluginArtifactBinding,
    ResolvedPluginPackage,
    materialize_pinned_plugin_artifacts,
)
from perdura.infra.runtime.context_agent_creation import (
    ContextAgentCreation,
)
from perdura.infra.runtime.context_submission_files import (
    ManagedPublicationFileSource,
    PreparedPublicationFile,
    protected_by_policy,
    unpermitted_read,
)
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution.attachment_materialization import (
    materialize_context_attachments,
)
from perdura.infra.runtime.execution.code_run_sandbox import ResidentCodeRunExecutor
from perdura.infra.runtime.execution.eager_mcp_activation import (
    mcp_servers_connected_ahead,
)
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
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
from perdura.infra.runtime.execution.run_owned_operation_factory import (
    CodeRunOperations,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.python_value_repository import (
    FilesystemPythonValueRepository,
)
from perdura.infra.runtime.sandbox.code_run_context import CONTEXT_READ, MAINTAIN
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CodeRunFileLimit,
    CodeRunLoopBlock,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    FilesystemViewLookup,
    UnpublishedHostStorageError,
)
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
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.queries import (
    channel_by_id,
    members_for_channel,
    message_by_id,
)
from perdura.kernel.communication.transform import projected_attachments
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
from perdura.kernel.context.delegation import DELEGATION_SETTLED, DelegationSettled
from perdura.kernel.context.delegation_records import (
    DelegationOutcome,
    DelegationRecord,
)
from perdura.kernel.context.events.registration import subscription_handle_row
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.observation import context_read_observation
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.context.operation_source import (
    calling_code,
    calls_left_by_code,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.projection import (
    project_work_item_handle_data,
    project_work_terminal,
)
from perdura.kernel.context.work.publications import PublishedResult
from perdura.kernel.context.work.records import (
    WorkCancellationOutcome,
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.context.work_ref_locations import work_ref_locations
from perdura.kernel.execution.code_run_context import code_run_context_binding
from perdura.kernel.execution.context_state_elements import (
    WorkspaceReading,
    WorkspaceStatus,
    workspace_reading,
)
from perdura.kernel.execution.handle_recovery import plan_handle_recovery
from perdura.kernel.execution.inference_prompt import ChangedSource
from perdura.kernel.execution.namespace_generation import (
    NamespaceCodeRunOwner,
    NamespaceGenerationCommit,
    NamespaceHandleBinding,
)
from perdura.kernel.execution.namespace_publication import NamespacePublication
from perdura.kernel.execution.namespace_state import CodeRunContextBinding
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_namespace_restore,
)
from perdura.kernel.execution.unreferenced_resources import unreferenced_resources
from perdura.kernel.inbox.entries import inbox_entry_named
from perdura.kernel.inbox.inputs import is_opening_input
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.generation_recovery import (
    namespace_lineage,
    namespace_restore_notes,
    read_latest_namespace_generation,
)
from perdura.kernel.run.runtime_projection import (
    call_limit_sentence,
    code_call_security,
    code_run_security,
    instance_flags,
    limit_sentence,
    narrower_sandbox,
    with_run_security,
)
from perdura.kernel.vfs.port import IVFSDispatcher
from perdura.primitive.durable_io import make_directories
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    StepId,
    WorkItemId,
)
from perdura.primitive.object_identity import ObjectKind, is_short_object_id
from pydantic import BaseModel, ConfigDict, Field, ValidationError


def _work_item_value(item: WorkItemRecord) -> JsonObject:
    """A WorkItem as a delegator's handle reads it."""

    return {
        "context_id": str(item.context_id),
        "work_item_id": str(item.work_item_id),
        "goal": item.goal,
        "phase": item.phase.value,
        **({} if item.progress is None else {"progress": item.progress}),
    }


def _delegated_item_value(
    owner: ContextState,
    item: WorkItemRecord,
    terminal: WorkTerminal,
    paths: tuple[str, ...],
) -> JsonObject:
    """A settled item as its delegator reads it.

    The owner's ``attachments`` name versions only the owner can attach; the
    delegator reads the paths of its own copies there.
    """

    value = project_work_item_handle_data(
        owner.work,
        item.work_item_id,
        user_timezone=None,
        ref_locations={},
        results=work_results(owner),
    )
    value.update(project_work_terminal(owner.work, terminal, work_results(owner)))
    result = value["result"]
    if isinstance(result, dict):
        value["result"] = {**result, "attachments": list(paths)}
    value["files"] = result.get("files", []) if isinstance(result, dict) else []
    value["progress"] = item.progress
    return value


def _settled_input(
    state: ContextState, delegation: DelegationRecord, operation_id: OperationId
) -> tuple[DelegationOutcome | None, JsonObject]:
    """The exact terminal this live wait claimed, or the source's recorded end."""
    fallback: JsonObject = {}
    # A claim of a wait that has not ended is live.
    for item in state.inbox.entries:
        claim = item.claimed_by
        if (
            item.channel_id is not None
            or claim is None
            or claim.kind is not InputClaimKind.CODE
        ):
            continue
        entry = inbox_entry_named(state, item.message_id, DELEGATION_SETTLED)
        if entry is None:
            continue
        settled = DelegationSettled.model_validate(entry.body)
        if (
            settled.delegation_id,
            settled.receiver_context_id,
            settled.work_item_id,
        ) != (
            delegation.delegation_id,
            delegation.receiver_context_id,
            delegation.work_item_id,
        ):
            continue
        claimed: JsonObject = {"claimed_input": str(item.source_message_id)}
        if claim.consumer_id == str(operation_id):
            return settled.outcome, claimed
        holder = state.current_operations.get(OperationId(claim.consumer_id))
        if (
            settled.outcome == delegation.outcome
            and holder is not None
            and holder.phase
            in {OperationPhase.EXECUTING, OperationPhase.REQUEST_COMMITTED}
        ):
            fallback = claimed
    return delegation.outcome, fallback


class WorkCompletionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    work_item_id: WorkItemId = Field(min_length=1)


class WorkCancelRequest(WorkCompletionRequest):
    result: WorkCancellationOutcome = WorkCancellationOutcome.ABANDONED
    note: str | None = None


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


def _directory_places_below(
    directory: ContextDirectory, context_id: ContextId, ancestor: ContextId
) -> bool:
    """Whether the Instance directory provisioned `context_id` under `ancestor`."""

    parents = {
        entry.intent.context_id: entry.intent.parent_context_id
        for entry in directory.entries
    }
    seen: set[ContextId] = set()
    current = parents.get(context_id)
    while current is not None and current not in seen:
        if current == ancestor:
            return True
        seen.add(current)
        current = parents.get(current)
    return False


def _current_work_item(
    owner: ContextState, work_item_id: WorkItemId, *, delegated: bool = False
) -> JsonObject:
    """A WorkItem's committed fields, as its owner holds them now.

    A delegator reads another Context's item: the citations locate in that
    owner's mailboxes, whose history a delegator's read does not load.
    """

    item = owner.work.require(work_item_id)
    fields = project_work_item_handle_data(
        owner.work,
        work_item_id,
        user_timezone=None,
        ref_locations={}
        if delegated
        else work_ref_locations(
            owner, (ref.message_id for ref in item.refs if ref.message_id)
        ),
        results=work_results(owner),
    )
    fields["progress"] = item.progress
    return fields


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
    if state.work.get(WorkItemId(object_id)) is not None:
        return ResolvedObject(
            handle_type="WorkItemHandle",
            fields=_current_work_item(state, WorkItemId(object_id)),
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
    subscription = state.events.get(SubscriptionId(object_id))
    if (
        subscription is not None
        and subscription.subscription.owner_context_id == state.record.context_id
    ):
        return ResolvedObject(
            handle_type="EventSubscriptionHandle",
            fields=subscription_handle_row(subscription),
        )
    return None


async def workspace_readings(
    runtime: CodeHostServices, personal_id: ContextId
) -> tuple[WorkspaceReading, ...]:
    """Personal's open Workspaces, each read from its own current state.

    A Workspace whose owner cannot serve is listed as unavailable, with why.
    """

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
        except ContextRuntimeUnavailableError as unavailable:
            # Its owner cannot serve: Personal reads that, and why, instead
            # of losing the Workspace from its directory.
            readings.append(
                WorkspaceReading(
                    context_id=intent.context_id,
                    name=intent.title,
                    instructions=intent.instructions,
                    status=WorkspaceStatus.UNAVAILABLE,
                    unavailable_reason=unavailable.agent_sentence,
                )
            )
            continue
        readings.append(workspace_reading(state))
    return tuple(readings)


class PublicationFiles(Protocol):
    """The files of this Context, as its process or the Host sees them."""

    def call_files(self) -> AbstractContextManager[FilesystemViewLookup]:
        """The files one call prepares its targets in."""
        ...

    @property
    def projection(self) -> ContextFilesystemProjection: ...

    def read(self, path: str, policy: CurrentFilePolicy) -> PreparedPublicationFile: ...


class CodeCallOperations(Protocol):
    """The Host operations of one recorded call this Context's code made."""

    async def __call__(
        self, operation_id: OperationId, origin: CodeRunOperationOrigin
    ) -> RunOwnedOperationExecutor: ...


_DOWNLOAD = "web.download"
_TOOL_MCP_PLUGIN = "tool-mcp"
_DOWNLOAD_CANCEL = "web.download_cancel"

_AWAIT_COMPLETION = "work.await_completion"

# What this module answers itself. The drivers carry out every other
# operation of code, as they do for a Step.
_ANSWERED_HERE = frozenset(
    {AWAIT_MESSAGE_REPLY, OBJECT_GET, CONTEXT_READ, MAINTAIN, _AWAIT_COMPLETION}
)


@dataclass(frozen=True)
class _CodeSubmissionFiles:
    """Read what code publishes through the files its own process holds.

    A call may wait for a person before its files are read, so each read asks
    what the Context may read then.
    """

    publications: PublicationFiles
    context_id: ContextId
    policy_held: Callable[[], Awaitable[CurrentFilePolicy]]

    async def read_held(self, caller: ContextCaller, path: str) -> SubmissionFile:
        if caller.context_id != self.context_id:
            raise PermissionError("Publication belongs to another Context")
        policy = await self.policy_held()
        try:
            file = await to_thread.run_sync(self.publications.read, path, policy)
        except UnpublishedHostStorageError as error:
            # A process of the narrower sandbox cannot see a protected file
            # either, and then it is refused as Host storage is.
            named = Path(normpath(self.publications.projection.workdir / path))
            if protected_by_policy(named, policy):
                raise unpermitted_read(path) from error
            raise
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


def _mcp_to_connect_ahead(
    runtime: CodeHostServices,
    configuration: ResolvedContext,
    registry: PluginRegistry,
) -> dict[str, str]:
    """The configured MCP servers a Context connects ahead, by Handle name."""

    return mcp_servers_connected_ahead(
        project_context_runtime_config(
            PluginName(_TOOL_MCP_PLUGIN),
            configuration=configuration,
            registry=registry,
            secret_backend=runtime.secret_backend,
        )
    )


@dataclass(frozen=True)
class ContextCodeEffects:
    runtime: CodeHostServices
    context_id: ContextId
    publications: PublicationFiles
    conversations: ContextConversationDispatcher
    downloads: IVFSDispatcher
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

        return name not in _ANSWERED_HERE and name not in WAIT_ONLY_SYSCALLS

    async def _file_policy(self, state: ContextState) -> CurrentFilePolicy:
        """This Context's current policy under the flags of the calling code."""

        return with_run_security(
            await self.runtime.configurations.runtime_file_policy(state),
            self.security,
        )

    async def _file_policy_held(self) -> CurrentFilePolicy:
        """This Context's policy as it is; the caller holds the coordinator."""

        self.runtime.coordinator.require_held()
        return await self._file_policy(
            await self.runtime.contexts.current(self.context_id)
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
            if request.name in _ANSWERED_HERE:
                outcome = await effects._perform(
                    request, operation_id, origin, deadline
                )
            else:
                outcome = await effects._through_drivers(
                    request, operation_id, origin, step_id, deadline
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
        try:
            self._require_available(request, configuration, selected)
        except PermissionError as refusal:
            return RecordedSyscallFailure(
                error=normalize_vfs_error(
                    refusal, type(self).__name__, operation_id=operation_id
                )
            )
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
                submission_files=_CodeSubmissionFiles(
                    self.publications, self.context_id, self._file_policy_held
                ),
                cancel_delegated=self._cancel_delegated,
            ),
        )
        with self.publications.call_files() as files:
            context = await code_run_kernel_context(
                runtime,
                request=request,
                operations=operations,
                contexts=CodeContextOperations(
                    runtime,
                    operations,
                    self.conversations,
                    self.creation,
                    self.capabilities,
                    self.security,
                    self._attacher,
                    _work_item_value,
                ),
                configuration=configuration,
                policy=policy,
                security=self.security,
                filesystem=self.publications.projection,
                files=files,
                network=call_network(
                    runtime, self.context_id, self.network, operations, operation_id
                ),
                deadline=deadline,
            )
            with (
                nullcontext()
                if self.crosses_effect_barrier(request.name)
                else bind_effect_barrier(_already_started)
            ):
                return await BoundVfsSyscallExecutor(
                    dispatcher=self._dispatcher(state, request, selected),
                    context_factory=lambda **_call: context,
                    callable_documentation=(
                        selected.registry.resolve_callable_documentation
                    ),
                ).execute(
                    request,
                    operation_id=operation_id,
                    origin=origin,
                    step_id=step_id,
                    deadline=deadline,
                )

    def _require_available(
        self,
        request: SyscallRequest,
        configuration: ResolvedContext,
        selected: ContextRuntimeView,
    ) -> None:
        require_available_to_code(
            selected.registry,
            configuration,
            str(request.name),
            validate_json_object_projection(
                request.arguments, location="Arguments of a call of code"
            ),
            caller=self.context_id,
        )
        # The Host's own driver serves a download, so the Plugins this Context
        # disabled are read here and not from the drivers it has.
        if request.name == _DOWNLOAD and not any(
            tool.qualified_name == _DOWNLOAD
            for tool in selected.registry.build_context_tool_docs_snapshot(
                configuration
            ).tool_specs
        ):
            raise PermissionError(
                "Web download is outside the current tool availability"
            )

    def _dispatcher(
        self, state: ContextState, request: SyscallRequest, selected: ContextRuntimeView
    ) -> IVFSDispatcher:
        """The drivers of this call: a download of code belongs to the Host.

        It outlives the process and the Run configuration that started it.
        """

        if request.name == _DOWNLOAD:
            return self.downloads
        if request.name == _DOWNLOAD_CANCEL and isinstance(request.arguments, dict):
            target = state.operations.get(
                OperationId(str(request.arguments.get("operation_id")))
            )
            if target is not None and target.run_id is None:
                return self.downloads
        return selected.dispatcher

    async def _resting_on(
        self, request: SyscallRequest, operation_id: OperationId
    ) -> "ContextCodeEffects":
        """These effects bound to the sources a call names.

        They are compared here, so a stale call prepares nothing, and again
        in ``_confirm_sources_held`` where its effect commits.
        """

        state = await self.runtime.contexts.snapshot(self.context_id)
        operation = state.operations.get(operation_id)
        claim = None if operation is None else calling_code(state, operation)
        if claim is None:
            raise PermissionError("based_on requires its current CodeRun")
        effects = replace(self, basis=SourceBasis.of(state, request.based_on, claim))
        await effects._confirm_pages()
        async with self.runtime.coordinator.hold():
            await effects._confirm_sources_held()
        return effects

    async def _confirm_pages(self) -> None:
        """Refuse a call when a page it rests on changed. Asks the pages."""

        if self.basis is not None:
            await self.basis.require_pages(self.runtime.page_reader(self.network))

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
            except (
                ContextLineageNotOpen,
                LookupError,
                PermissionDeniedError,
                ValueError,
            ) as refusal:
                return RecordedSyscallFailure(
                    error=normalize_vfs_error(
                        refusal, type(self).__name__, operation_id=operation_id
                    )
                )
            except ContextAccessDenied as refusal:
                return RecordedSyscallFailure(
                    error=expected_syscall_error(
                        str(refusal),
                        category=SyscallErrorCategory.POLICY,
                        code=SyscallErrorCode("context_access_denied"),
                        summary=str(refusal),
                        details={},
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
        if request.name == _AWAIT_COMPLETION:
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
            except (ContextDeletedError, ContextRuntimeUnavailableError) as lost:
                # The owner cannot end the WorkItem now: the wait states why.
                unavailable = isinstance(lost, ContextRuntimeUnavailableError)
                return RecordedSyscallFailure(
                    error=expected_syscall_error(
                        lost.agent_sentence,
                        category=SyscallErrorCategory.EXTERNAL
                        if unavailable
                        else SyscallErrorCategory.VALIDATION,
                        code=SyscallErrorCode(
                            "context_unavailable" if unavailable else "context_deleted"
                        ),
                        summary=str(lost),
                        details={"context_id": str(lost.context_id)},
                    )
                )
            return RecordedSyscallSuccess(result=SyscallResult(value=value))
        raise PermissionError("This operation has no CodeRun authority")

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
                    request = await runtime.contexts.read_message(
                        self.context_id, anchor
                    )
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
            delegated = next(
                (
                    record
                    for record in state.delegations
                    if record.work_item_id == object_id
                ),
                None,
            )
            if delegated is not None:
                return await self._delegated_object(delegated)
            if is_opening_input(state, MessageId(object_id)):
                # The opening is the input that made this Agent: its
                # instructions are what the first inference answers.
                object_id = str(self.context_id)
            if not is_short_object_id(object_id) or is_short_object_id(
                object_id, ObjectKind.AGENT
            ):
                try:
                    target = (
                        state
                        if object_id == self.context_id
                        else await runtime.contexts.current(ContextId(object_id))
                    )
                except LookupError:
                    target = None
                except ContextRuntimeUnavailableError as unavailable:
                    if not _directory_places_below(
                        runtime.catalog.state.contexts,
                        ContextId(object_id),
                        self.context_id,
                    ):
                        raise
                    # A Context this Agent controls whose owner cannot serve
                    # reads as unavailable, with the cause a call through the
                    # Handle is refused with.
                    return ResolvedObject(
                        handle_type="AgentHandle",
                        fields=unavailable.agent_handle_fields(ContextId(object_id)),
                    )
                if target is not None:
                    require_context_control_access(
                        await runtime.configurations.lineage_for_held(target),
                        self.context_id,
                        FileAccess.READ_ONLY,
                    )
                    observation = await context_read_observation(
                        target, runtime.contexts
                    )
                    return ResolvedObject(
                        handle_type="AgentHandle",
                        fields=validate_json_object_projection(
                            observation.model_dump(mode="json"),
                            location="native AgentHandle observation",
                        ),
                    )
        raise LookupError(f"No object this Agent can reach has the id {object_id!r}")

    async def _delegated_object(self, delegated: DelegationRecord) -> ResolvedObject:
        """A WorkItem this Agent delegated, read from its owner when it serves."""

        fields: JsonObject = {
            "context_id": str(delegated.receiver_context_id),
            "work_item_id": str(delegated.work_item_id),
            "goal": delegated.task,
            "phase": (
                WorkPhase.ACTIVE.value
                if delegated.outcome is None
                else delegated.outcome.phase.value
            ),
        }
        try:
            owner = await self.runtime.contexts.current(delegated.receiver_context_id)
        except (LookupError, ContextRuntimeUnavailableError):
            # The ledger row still names the item; a call through the Handle
            # states why its owner cannot serve.
            return ResolvedObject(handle_type="WorkItemHandle", fields=fields)
        if owner.work.get(delegated.work_item_id) is not None:
            fields = _current_work_item(owner, delegated.work_item_id, delegated=True)
        return ResolvedObject(handle_type="WorkItemHandle", fields=fields)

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
            maintenance = (
                inference if submission is not None and submission.maintenance else None
            )
            view = context_view(
                state,
                maintenance_run=None if maintenance is None else maintenance.run_id,
                maintenance_inference=None
                if maintenance is None
                else maintenance.operation_id,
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

    async def _await_work_completion(
        self,
        request: WorkCompletionRequest,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        """Wait for one WorkItem to end and return how it ended.

        A WorkItem this Agent delegated ends for it when the result reached its
        own ledger; the wait then takes that input, so it wakes nobody. Any
        other WorkItem is read from its owner's indexed terminal facts.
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
                        or not isinstance(operation, NativeOperationRecord)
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
                    item = target.work.get(request.work_item_id)
                    if item is None or item.context_id != request.context_id:
                        raise PermissionError("WorkItem is unavailable in this Context")
                    delegated = (
                        None
                        if target is source or item.delegation is None
                        else source.delegation(item.delegation.delegation_id)
                    )
                    policy = (
                        source_policy
                        if target is source
                        else await self._worker_policy(target, delegated, source_policy)
                    )
                    if delegated is None:
                        require_context_control_access(
                            policy.lineage, self.context_id, FileAccess.READ_ONLY
                        )
                    elif item.delegation is None or (
                        item.delegation.delegator_context_id != self.context_id
                        or delegated.receiver_context_id != request.context_id
                        or delegated.work_item_id != item.work_item_id
                        or delegated.request_message_id
                        != item.delegation.request_message_id
                    ):
                        raise PermissionError(
                            "WorkItem delegation belongs to another owner"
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
                        outcome, claimed_input = _settled_input(
                            source, delegated, operation_id
                        )
                        if outcome is not None:
                            terminal = await runtime.contexts.read_work_terminal(
                                request.context_id,
                                item.work_item_id,
                                outcome.terminal_message_id,
                                through=target.log_position,
                            )
                            if (
                                terminal is None
                                or terminal.phase != outcome.phase
                                or (
                                    outcome.cancellation is not None
                                    and terminal.cancellation != outcome.cancellation
                                )
                            ):
                                raise ValueError(
                                    "Delegation receipt has no matching owner terminal"
                                )
                            return {
                                **_delegated_item_value(
                                    target,
                                    item,
                                    terminal,
                                    await self._delivered_paths_held(source, outcome),
                                ),
                                **terminal_result(terminal),
                                **claimed_input,
                            }
                        if (
                            target.record.lifecycle is ContextLifecycle.CLOSED
                            and not item.phase.is_terminal
                        ):
                            raise PermissionError(OWNER_CLOSED_REASON)
                    else:
                        if cursor is None:
                            if target is source:
                                if operation.request_position is None:
                                    raise PermissionError(
                                        "WorkItem wait has no committed request"
                                    )
                                cursor = operation.request_position
                            else:
                                cursor = target.log_position
                        terminal = await runtime.contexts.first_work_terminal_after(
                            request.context_id,
                            item.work_item_id,
                            after=cursor,
                            through=target.log_position,
                        )
                        if terminal is None and item.phase.is_terminal:
                            terminal = (
                                await runtime.contexts.latest_work_terminal(
                                    request.context_id,
                                    item.work_item_id,
                                    through=target.log_position,
                                )
                                if item.terminal_message_id is None
                                else await runtime.contexts.read_work_terminal(
                                    request.context_id,
                                    item.work_item_id,
                                    item.terminal_message_id,
                                    through=target.log_position,
                                )
                            )
                            if terminal is None or terminal.phase != item.phase:
                                raise ValueError(
                                    "Current WorkItem has no matching terminal fact"
                                )
                        if terminal is not None:
                            return {
                                **project_work_terminal(
                                    target.work, terminal, work_results(target)
                                ),
                                **terminal_result(terminal),
                            }
                while True:
                    changes = await subscription.receive()
                    if changes.unscoped or not relevant.isdisjoint(changes.contexts):
                        break
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    async def _delivered_paths_held(
        self, state: ContextState, outcome: DelegationOutcome
    ) -> tuple[str, ...]:
        """Write the files this end delivered below the Agent; return their paths."""

        if not outcome.attachments:
            return ()
        runtime = self.runtime
        root = runtime.authorities.filesystems.context_projection_held(
            await runtime.configurations.configuration_for_held(state)
        ).shared_root
        await to_thread.run_sync(
            partial(
                materialize_context_attachments,
                state=state,
                instance_root=runtime.instance_root,
                context_id=self.context_id,
                private_root=root,
                only_missing=True,
                selected_attachments=outcome.attachments,
            )
        )
        return tuple(
            item.path
            for item in projected_attachments(outcome.attachments, private_root=root)
        )

    async def _worker_policy(
        self,
        target: ContextState,
        delegated: DelegationRecord | None,
        source_policy: CurrentFilePolicy,
    ) -> CurrentFilePolicy:
        """The policy a wait reads another Agent's WorkItem under.

        Perdura closes a child that finished its work; the result of a task
        this Agent delegated is in its own ledger, so the wait goes on under
        this Agent's policy. Any other WorkItem of a closed Agent is refused.
        """

        try:
            return await self.runtime.configurations.runtime_file_policy(target)
        except ContextLifecycleRefused:
            if delegated is None:
                raise PermissionError(
                    "The Agent that owns this WorkItem is closed"
                ) from None
            return source_policy


class CodeRunDownloads(CodeRunHandleWork, Protocol):
    """The Host's downloads for CodeRuns, which end with their Context."""

    async def open_context(self, context_id: ContextId) -> IVFSDispatcher: ...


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
        is_current: Callable[[ContextState], Awaitable[bool]],
        close_sessions: Callable[[], Awaitable[None]],
        reconcile_sessions: Callable[
            [tuple[NamespaceHandleBinding, ...]], Awaitable[None]
        ],
        reconcile_committed_sessions: Callable[[], Awaitable[None]],
    ) -> None:
        self._is_current = is_current
        self._close_sessions = close_sessions
        self._reconcile_sessions = reconcile_sessions
        self._reconcile_committed_sessions = reconcile_committed_sessions
        self._value_limit = value_limit
        self._execute = execute
        self._process = process
        self._publication = publication
        self._contexts = contexts
        self._owner = owner
        self._commit = Lock()
        self._running = 0

    async def __call__(
        self,
        submission: CodeRunSubmission,
        claim: CodeRunClaim,
        settle: SettleCodeRunCallback,
    ) -> CodeRunSettlement:
        async with self._commit:
            self._running += 1
        registered = True
        try:
            origin = submission.inference_origin
            with get_tracer().start_as_current_span(
                "code_run",
                attributes={
                    "perdura.context_id": str(self._owner),
                    "perdura.code_run_id": str(claim.code_run_id),
                    **(
                        {}
                        if origin is None
                        else {"perdura.inference_id": str(origin.operation_id)}
                    ),
                },
            ):
                reads: list[tuple[str, ...]] = []
                with self._process.code_run_source(claim.code_run_id):
                    settlement = await self._execute(
                        submission, claim, on_namespace_reads=reads.append
                    )
            namespace = None
            async with self._commit:
                # A cancelled CodeRun was stopped because its authority, goal or
                # operator said so; what it bound is not committed. Maintenance
                # code curates the context and binds nothing for the Agent.
                bindings = None
                if not submission.maintenance and settlement.outcome not in {
                    CodeRunOutcome.INTERRUPTED,
                    CodeRunOutcome.CANCELLED,
                }:
                    current = await self._contexts.current(self._owner)
                    command_id = code_run_settlement_command_id(claim.claim_id)
                    reference, manifest = await self._publication.publish(
                        self._process.dump_current_task_namespace,
                        owner=NamespaceCodeRunOwner(claim_id=claim.claim_id),
                        command_id=command_id,
                        terminal_message_id=derive_message_id(command_id, 0),
                    )
                    bindings = manifest.handle_bindings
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
                    namespace = namespace.model_copy(
                        update={"read_public_paths": reads[0] if reads else ()}
                    )
                await settle(settlement, namespace=namespace)
                if self._running == 1:
                    if bindings is None:
                        await self._reconcile_committed_sessions()
                    else:
                        await self._reconcile_sessions(bindings)
                self._running -= 1
                registered = False
            return settlement
        finally:
            if registered:
                with CancelScope(shield=True):
                    async with self._commit:
                        self._running -= 1

    @property
    def accepts_code(self) -> bool:
        return self._process.accepts_code

    async def cancel(self, claim: CodeRunClaim) -> bool:
        return await self._process.cancel_code(str(claim.claim_id))

    def stop_points(self) -> dict[str, CodeRunStopPoint]:
        return self._process.code_run_positions()

    def loop_block(self) -> CodeRunLoopBlock | None:
        return self._process.code_run_loop_block()

    async def is_current(self, state: ContextState) -> bool:
        return await self._is_current(state)

    async def close_sessions(self) -> None:
        await self._close_sessions()

    async def reconcile_sessions(self) -> None:
        async with self._commit:
            if self._running == 0:
                await self._reconcile_committed_sessions()


def _materialize_plugin_files(
    runtime: CodeHostServices,
    configuration: ResolvedContext,
    *,
    target_root: Path,
    marker_root: Path,
) -> None:
    """Copy the packaged files of each selected Plugin where its code reads them.

    A Skill's references, scripts and assets land at
    ``me.agentdir/skills/<plugin>/<skill>/``. The copy is converged against
    its marker, so a Plugin already in place is not copied again.
    """

    def storage_guard() -> None:
        if not runtime.storage_available():
            raise OSError("Instance storage is unavailable")

    for selected in configuration.plugins:
        binding = selected.binding
        if binding is None:
            continue
        source = runtime.plugins.exact_pinned_package(runtime.catalog, binding)
        package = ResolvedPluginPackage(
            name=binding.name,
            version=binding.version,
            content=source.content,
            content_digest=binding.content_digest,
            manifest=source.manifest,
        )
        pin = PinnedPluginArtifactBinding(
            name=binding.name,
            version=binding.version,
            content_digest=binding.content_digest,
            manifest=source.manifest,
        )
        for scope in (ArtifactCopyScope.CONTEXT, ArtifactCopyScope.RUN):
            materialize_pinned_plugin_artifacts(
                binding=pin,
                package=package,
                scope=scope,
                target_root=target_root,
                marker_root=marker_root,
                storage_guard=storage_guard,
            )


def _started_with(
    configuration: ResolvedContext, registry: PluginRegistry
) -> tuple[object, ...]:
    """What of a Context's configuration its process keeps from its start."""

    return (
        configuration.settings.user_timezone,
        [(plugin.name, plugin.binding) for plugin in configuration.plugins],
        code_run_tool_docs(registry, configuration),
    )


@dataclass(frozen=True)
class ContextCodeRuntimeFactory:
    runtime: CodeHostServices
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
            await runtime.configurations.prepared_resident(context_id)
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
            secret_parameters=registry.resolve_syscall_secret_parameters,
            callable_documentation=registry.resolve_callable_documentation,
            hook_registry=registry.hook_registry,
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
                    im_admission=await runtime.im_admission(owner),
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
        # Any other opener of the Instance cache deletes an entry nobody holds,
        # so the process holds its runtime files from before it starts until it
        # has closed.
        with self.runtime.context_runtime_cache.hold(
            context_runtime_cache_key(first_submission.context_id),
            build=Path.mkdir,
            verify=Path.is_dir,
        ):
            async with self._resident_process(
                first_submission, file_policy=file_policy
            ) as execute:
                yield execute

    @asynccontextmanager
    async def _resident_process(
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
            tool_docs = code_run_tool_docs(registry, configuration)
            links = link_map_for_tools(tool_docs.tool_specs)
            modules = registry.build_module_specs_for(links)
            provider_env_mutators = registry.provider_registry.sandbox_env_mutators(
                chain=contribution_owner_chain(
                    context_lineage=tuple(
                        node.context_id for node in configuration.lineage
                    )
                )
            )
            identity = f"code-{token_hex(16)}"
            # The process's death handler writes its core dump here.
            for directory in (
                artifacts,
                media,
                runtime_root / "package-cache",
                core_dump_root(artifacts, identity),
            ):
                make_directories(directory)

        await runtime.environment.ensure(
            runtime_root=environment,
            shared_dir=filesystem.shared_root,
            context_id=owner,
        )
        await to_thread.run_sync(
            partial(
                _materialize_plugin_files,
                runtime,
                configuration,
                target_root=filesystem.shared_root,
                marker_root=context_store_root(root, owner) / "runtime-state",
            )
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
                runtime_identity=identity,
                host_environment=runtime.host_environment,
                context_id=owner,
                run_id=None,
                builtin_module_specs=tuple(modules),
                top_level_tool_specs=tuple(
                    ToolClassSpec.model_validate(spec)
                    for spec in registry.build_top_level_tool_specs_for(links)
                ),
                tool_docs_snapshot=tool_docs,
                handle_classes=registry.handle_classes,
                storage_available=runtime.storage_available,
                shared_blob_owners_root=instance_shared_blob_owners_root(root),
                python_runtime_source=runtime.environment.require_python_runtime_source,
                silence_timeout=runtime.security.sandbox_silence_timeout,
                sandbox_ctx_setter_spec={
                    "module": "perdura.abi.execution.current_context",
                    "callable": "set_sandbox_ctx",
                },
                timezone_name=configuration.settings.user_timezone,
                provider_env_mutators=provider_env_mutators,
                sandbox_profile=compiled.profile,
                process_boundary=boundary,
                process_registry=runtime.process_registry,
                process_home_registry=runtime.process_home_registry,
                filesystem_sources=compiled.sources,
                filesystem_ownership=compiled.ownership,
                filesystem_bindings=compiled.bindings,
                runtime_ipc_profile=profile,
                spare_processes=runtime.spare_processes,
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
            restore_notes: tuple[str, ...] = ()
            stored = (
                await read_latest_namespace_generation(store, owner, lineage)
                if lineage
                else None
            )
            if lineage and stored is None:
                # Nothing committed can be read: the code starts on an empty
                # namespace and is told so.
                logger.warning(
                    "No committed namespace of the Context could be read; "
                    "context_id={}",
                    owner,
                )
                restore_notes = namespace_restore_notes(lineage, None, None)
            if stored is not None:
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
                restore_notes = namespace_restore_notes(
                    lineage, stored, generation, recovery.report
                )
            user_timezone = configuration.settings.user_timezone
            mcp_ahead = _mcp_to_connect_ahead(runtime, configuration, registry)

            async def context_binding() -> CodeRunContextBinding:
                nonlocal mcp_ahead
                state = await runtime.contexts.current(owner)
                # The Context's first CodeRun connects them; its Handles stay.
                connect_mcp = {} if state.code_runs.settled else mcp_ahead
                mcp_ahead = {}
                return code_run_context_binding(
                    state,
                    workspace=filesystem.workdir,
                    agentdir=filesystem.shared_root,
                    userdir=filesystem.user_root,
                    user_timezone=user_timezone,
                    threshold_bytes=runtime.security.write_capture_threshold_bytes,
                    connect_mcp=connect_mcp,
                )

            async def started_as_now(state: ContextState) -> bool:
                async with runtime.coordinator.hold():
                    current = await runtime.configurations.configuration_for_held(state)
                    return _started_with(
                        current,
                        runtime.configurations.runtime_for(current).registry,
                    ) == _started_with(configuration, registry)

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

            async def close_sessions() -> None:
                async with runtime.coordinator.hold():
                    state = await runtime.contexts.current(owner)
                    if state.record.lifecycle is not ContextLifecycle.OPEN:
                        # A closing Context ends its sessions with its close.
                        return
                    configuration = await runtime.configurations.configuration_for_held(
                        state
                    )
                    try:
                        lineage = (
                            await runtime.configurations.runtime_file_policy(state)
                        ).lineage
                    except ContextLifecycleRefused:
                        # An ancestor is closing, and its close ends this one.
                        return
                index = runtime.configurations.runtime_for(
                    configuration
                ).resource_authority_index
                chain = contribution_owner_chain(
                    context_lineage=tuple(node.context_id for node in lineage.nodes)
                )
                for authority in index.session_authorities(chain=chain):
                    for resource in authority.held_by(context_id=owner):
                        try:
                            await authority.release_held(resource, context_id=owner)
                        except Exception:
                            logger.exception(
                                "An idle session could not be closed; "
                                "context_id={} handle_type={}",
                                owner,
                                resource.handle_type,
                            )

            async def reconcile_sessions(
                bindings: tuple[NamespaceHandleBinding, ...],
            ) -> None:
                async with runtime.coordinator.hold():
                    state = await runtime.contexts.current(owner)
                    if state.record.lifecycle is not ContextLifecycle.OPEN:
                        # A closing Context ends its sessions with its close,
                        # and its File permissions are no longer read.
                        return
                    # A cancelled sandbox wait does not cancel its Host syscall.
                    # Any unsettled plugin operation could still acquire a session.
                    if any(
                        operation.phase is not OperationPhase.SETTLED
                        for operation in state.current_operations.operations
                    ):
                        return
                    current = await runtime.configurations.configuration_for_held(state)
                    try:
                        lineage = (
                            await runtime.configurations.runtime_file_policy(state)
                        ).lineage
                    except ContextLifecycleRefused:
                        # An ancestor is closing, and its close ends this one.
                        return
                index = runtime.configurations.runtime_for(
                    current
                ).resource_authority_index
                chain = contribution_owner_chain(
                    context_lineage=tuple(node.context_id for node in lineage.nodes)
                )
                for authority in index.session_authorities(chain=chain):
                    for resource in unreferenced_resources(
                        authority.held_by(context_id=owner), bindings
                    ):
                        try:
                            await authority.release_held(resource, context_id=owner)
                        except Exception:
                            logger.exception(
                                "An unreferenced session could not be closed; "
                                "context_id={} handle_type={}",
                                owner,
                                resource.handle_type,
                            )

            async def reconcile_committed_sessions() -> None:
                state = await runtime.contexts.snapshot(owner)
                lineage = namespace_lineage(
                    state, runtime.bootstrap.runtime.residency.namespace_generation_keep
                )
                if not lineage:
                    await reconcile_sessions(())
                    return
                stored = await read_latest_namespace_generation(store, owner, lineage)
                if stored is None:
                    # No generation could be read: the process started empty,
                    # so no committed handle holds a session.
                    await reconcile_sessions(())
                    return
                await reconcile_sessions(
                    decode_generation(stored.payload).handle_bindings
                )

            # A lost interpreter may leave sessions whose opening code never
            # committed a handle. Restore first, then reconcile before new code.
            await reconcile_committed_sessions()

            yield _ResidentCodeRuns(
                ResidentCodeRunExecutor(
                    owner,
                    process,
                    values,
                    runtime.clock,
                    context_binding,
                    file_limit,
                    restore_notes=restore_notes,
                ),
                process,
                publication,
                runtime.contexts,
                owner,
                runtime.security.max_var_value_len,
                started_as_now,
                close_sessions,
                reconcile_sessions,
                reconcile_committed_sessions,
            )
        finally:
            with CancelScope(shield=True):
                await process.aclose()
                await selected.driver_registry.release_process(owner)
