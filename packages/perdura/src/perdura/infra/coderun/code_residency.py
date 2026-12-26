"""Open the independent Context Python residency with the Host's sandbox policy."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from os.path import normpath
from pathlib import Path
from secrets import token_hex
from typing import NamedTuple, Protocol

from anyio import CancelScope, Lock, to_thread
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.handle_work import EffectEntry
from perdura.abi.execution.process_boundary import ProcessBoundaryKind
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.abi.execution.sandbox_policy import NO_REQUEST_FLAGS, RequestFlags
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationAuthorization,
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
    call_target,
    sent_message_id,
)
from perdura.app.context_delegation import (
    OWNER_CLOSED_REASON,
    Attach,
    owner_failed_reason,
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
from perdura.infra.runtime.effects.driver_call import DriverCall
from perdura.infra.runtime.effects.outcomes import normalize_vfs_error
from perdura.infra.runtime.effects.runner import ContextEffects, run_beside
from perdura.infra.runtime.effects.running import RunningEffects
from perdura.infra.runtime.execution.attachment_materialization import (
    held_attachments,
    materialize_attachments,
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
from perdura.infra.runtime.execution.recorded_runtime_factory import (
    recorded_handle_authorities,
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
from perdura.infra.runtime.runtime_observer import NamespaceGenerationObservation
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
from perdura.infra.runtime.source_questions import current_instructions
from perdura.infra.runtime.source_reconciliation import SourceBasis, SourceRefused
from perdura.infra.telemetry.otel import get_tracer
from perdura.kernel.communication.channel_rows import (
    channel_members,
    endpoint_row,
    is_member,
)
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    InteractionRequestContent,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.transform import projected_attachments
from perdura.kernel.context.code_run_binding_rows import code_run_context_binding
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
from perdura.kernel.context.context_view_rows import context_view
from perdura.kernel.context.delegation import DELEGATION_SETTLED, DelegationSettled
from perdura.kernel.context.delegation_records import (
    Delegation,
    DelegationOutcome,
)
from perdura.kernel.context.events.registration import subscription_handle_row
from perdura.kernel.context.events.subscription_reads import readable_subscription
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.flag_rows import code_call_flags, submitted_flags
from perdura.kernel.context.namespace_rows import namespace_lineage
from perdura.kernel.context.now import ContextNow, context_now
from perdura.kernel.context.observation_rows import (
    context_read_observation,
    with_recorded_result,
)
from perdura.kernel.context.open_lineage import ContextLifecycleRefused
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_SETTLEMENT,
    DELEGATION,
    MESSAGE,
    NAMESPACE,
    OPERATION,
    WORK_ITEM,
    context_of,
)
from perdura.kernel.context.work.end_rows import current_end, next_end, read_end
from perdura.kernel.context.work.projection import (
    work_item_handle_data,
    work_terminal_data,
)
from perdura.kernel.context.work.publications import PublishedResult
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
)
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.execution.current_state_rows import (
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
from perdura.kernel.inbox.claims import calling_code, claimed_answer, is_opening_input
from perdura.kernel.inbox.damaged_inputs import sound_inputs
from perdura.kernel.inbox.next_inference import failure_leaving_open
from perdura.kernel.instance.context_provisioning import (
    ContextDeletedError,
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.generation_recovery import (
    namespace_restore_notes,
    read_latest_namespace_generation,
)
from perdura.kernel.run.runtime_projection import (
    instance_flags,
    narrower_sandbox,
    with_run_security,
)
from perdura.kernel.syscall.operation_rows import calls_left_by_code, runs_now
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


def _awaited_end(
    rows: RowReader, item: WorkItemRecord, after: LogPosition
) -> WorkTerminal | None:
    """The first end since the wait began, or the one the item rests in."""

    ended = next_end(rows, item.work_item_id, after=after)
    if ended is not None or not item.phase.is_terminal:
        return ended
    ended = current_end(rows, item)
    if ended is None or ended.phase != item.phase:
        raise ValueError("Current WorkItem has no matching terminal fact")
    return ended


def _delegated_item_value(
    rows: RowReader,
    item: WorkItemRecord,
    terminal: WorkTerminal,
    paths: tuple[str, ...],
) -> JsonObject:
    """A settled item as its delegator reads it.

    The owner's ``attachments`` name versions only the owner can attach; the
    delegator reads the paths of its own copies there.
    """

    value = work_item_handle_data(rows, item, delegated=True)
    value.update(work_terminal_data(rows, item, terminal))
    result = value["result"]
    if isinstance(result, dict):
        value["result"] = {**result, "attachments": list(paths)}
    value["files"] = result.get("files", []) if isinstance(result, dict) else []
    return value


class _Delegated(NamedTuple):
    """One delegation of a WorkItem, and how it ended for the wait that asks."""

    record: Delegation
    outcome: DelegationOutcome | None
    claimed: JsonObject


def _delegated_work(
    rows: RowReader, work_item_id: WorkItemId, operation_id: OperationId
) -> dict[MessageId, _Delegated]:
    return {
        record.delegation_id: _Delegated(
            record, *_settled_input(rows, record, operation_id)
        )
        for record in rows.where(DELEGATION, "work_item", str(work_item_id))
    }


def _settled_input(
    rows: RowReader, delegation: Delegation, operation_id: OperationId
) -> tuple[DelegationOutcome | None, JsonObject]:
    """The exact terminal this live wait claimed, or the source's recorded end."""

    fallback: JsonObject = {}
    # A claim of a wait that has not ended is live.
    for item in sound_inputs(rows, "live"):
        claim = item.claimed_by
        if (
            item.name != DELEGATION_SETTLED
            or item.channel_id is not None
            or claim is None
            or claim.kind is not InputClaimKind.CODE
        ):
            continue
        settled = DelegationSettled.model_validate(item.body)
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
        holder = rows.get(OPERATION, claim.consumer_id)
        if (
            settled.outcome == delegation.outcome
            and holder is not None
            and holder.phase is not OperationPhase.SETTLED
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


def _authorization(
    operation_id: OperationId, rows: RowReader
) -> OperationAuthorization | None:
    operation = rows.get(OPERATION, str(operation_id))
    return None if operation is None else operation.authorization


def _live_call(
    rows: RowReader, origin: CodeRunOperationOrigin, operation_id: OperationId
) -> NativeOperationRecord:
    """The executing call that asks; refuse one whose code no longer runs."""

    context = context_of(rows)
    operation = rows.get(OPERATION, str(operation_id))
    if (
        operation is None
        or operation.origin != origin
        or operation.phase is not OperationPhase.EXECUTING
        or context.lifecycle is not ContextLifecycle.OPEN
        or context.paused
        or not runs_now(rows, origin)
    ):
        raise PermissionError("This read requires its live CodeRun operation")
    return operation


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


def _own_object(rows: RowReader, object_id: str) -> ResolvedObject | Delegation | None:
    """What this Context itself holds under one id."""

    context_id = context_of(rows).context_id
    own = context_endpoint_id(context_id)
    posted = rows.get(MESSAGE, object_id)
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
        sender = endpoint_row(rows, posted.sender_endpoint_id).endpoint.descriptor
        return ResolvedObject(
            handle_type="ChannelHandle",
            fields={
                "channel_id": str(posted.channel_id),
                "owner_context_id": str(context_id),
                "reply_to_message_id": object_id,
                "person_present": isinstance(sender, ImEndpointDescriptor)
                and bool(sender.session),
            },
        )
    item = rows.get(WORK_ITEM, object_id)
    if item is not None:
        return ResolvedObject(
            handle_type="WorkItemHandle", fields=work_item_handle_data(rows, item)
        )
    channel_id = ChannelId(object_id)
    if is_member(rows, channel_id, own):
        return ResolvedObject(
            handle_type="ChannelHandle",
            fields={
                "channel_id": object_id,
                "owner_context_id": str(context_id),
                "person_present": any(
                    resolve_endpoint_authority(member.descriptor)
                    is MessageAuthority.USER
                    for member in channel_members(rows, channel_id)
                ),
            },
        )
    subscription = readable_subscription(rows, object_id)
    if subscription is not None and (
        isinstance(subscription, StoredRowInvalid)
        or subscription.subscription.owner_context_id == context_id
    ):
        return ResolvedObject(
            handle_type="EventSubscriptionHandle",
            fields=subscription_handle_row(rows, subscription),
        )
    return next(iter(rows.where(DELEGATION, "work_item", object_id)), None)


def _open_workspace(rows: ContextRows) -> WorkspaceReading | None:
    return (
        workspace_reading(rows)
        if rows.context.lifecycle is ContextLifecycle.OPEN
        else None
    )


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
            reading = await runtime.contexts.read(intent.context_id, _open_workspace)
            if reading is not None:
                # Its rows answer also when nothing can be written to it.
                runtime.contexts.require_available(intent.context_id)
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
        if reading is not None:
            readings.append(reading)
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
        now = await effects.runtime.contexts.read(
            effects.context_id, partial(_authorization, self.operation_id)
        )
        if now != self.asked:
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
    running: RunningEffects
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

    async def _file_policy(self, state: ContextNow) -> CurrentFilePolicy:
        """This Context's current policy under the flags of the calling code."""

        return with_run_security(
            await self.runtime.configurations.runtime_file_policy(state),
            self.security,
        )

    async def _file_policy_held(self) -> CurrentFilePolicy:
        """This Context's policy as it is; the caller holds the coordinator."""

        self.runtime.coordinator.require_held()
        return await self._file_policy(await self.runtime.contexts.now(self.context_id))

    async def __call__(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry,
    ) -> RecordedSyscallOutcome:
        security, limited = await self.runtime.contexts.read(
            self.context_id, partial(code_call_flags, operation_id=operation_id)
        )
        effects = replace(self, security=security)
        try:
            if request.based_on:
                effects = await effects._resting_on(request, operation_id)
            if request.name in _ANSWERED_HERE:
                await entry.start(None)
                outcome = await effects._perform(request, operation_id, origin)
            else:
                driven: EffectEntry | None = entry
                if request.name in WAIT_ONLY_SYSCALLS:
                    # What a wait waits for is its own: it begins before the
                    # driver, and its driver has nothing more to start.
                    await entry.start(None)
                    driven = None
                outcome = await effects._through_drivers(
                    request, operation_id, origin, driven
                )
        except SourceRefused as refusal:
            return RecordedSyscallFailure(error=refusal.error)
        if (
            isinstance(outcome, RecordedSyscallFailure)
            and outcome.error.category is SyscallErrorCategory.POLICY
            and limited is not None
        ):
            outcome = outcome.model_copy(
                update={
                    "error": outcome.error.model_copy(
                        update={
                            "agent_sentence": f"{outcome.error.agent_sentence} {limited}"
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

    async def _cancel_handle_work(self, operation_id: OperationId) -> bool:
        if not self.running.owns(self.context_id, operation_id):
            return False
        return await self.running.cancel(operation_id)

    async def _through_drivers(
        self,
        request: SyscallRequest,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
        entry: EffectEntry | None,
    ) -> RecordedSyscallOutcome:
        """Carry the call out by the driver of its name."""

        runtime = self.runtime
        async with runtime.coordinator.hold():
            state = await runtime.contexts.now(self.context_id)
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
                await runtime.contexts.read(
                    self.context_id, partial(_authorization, operation_id)
                ),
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
                cancel_handle_work=self._cancel_handle_work,
                run_beside=partial(
                    run_beside, self.running, runtime.contexts, runtime.clock
                ),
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
                deadline=LocalDeadline.idle_only(),
            )
            return await DriverCall(
                await self._dispatcher(request, selected),
                context,
                selected.registry.resolve_callable_documentation,
            ).run(request, operation_id=operation_id, entry=entry)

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
            for tool in selected.registry.context_tool_docs(configuration).tool_specs
        ):
            raise PermissionError(
                "Web download is outside the current tool availability"
            )

    async def _dispatcher(
        self, request: SyscallRequest, selected: ContextRuntimeView
    ) -> IVFSDispatcher:
        """The drivers of this call: a download of code belongs to the Host.

        It outlives the process and the Run configuration that started it.
        """

        if request.name == _DOWNLOAD:
            return self.downloads
        if request.name == _DOWNLOAD_CANCEL and isinstance(request.arguments, dict):
            named = str(request.arguments.get("operation_id"))
            target = await self.runtime.contexts.read(
                self.context_id, lambda rows: rows.get(OPERATION, named)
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

        def basis(rows: ContextRows) -> SourceBasis:
            operation = rows.get(OPERATION, str(operation_id))
            claim = None if operation is None else calling_code(rows, operation)
            if claim is None:
                raise PermissionError("based_on requires its current CodeRun")
            return SourceBasis.of(rows, request.based_on, claim)

        effects = replace(
            self, basis=await self.runtime.contexts.read(self.context_id, basis)
        )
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
        policy = await self._file_policy(await runtime.contexts.now(self.context_id))
        await self.basis.require_held(
            await runtime.contexts.read(self.context_id, current_instructions),
            lambda path: self.publications.read(path, policy).content,
        )

    async def _perform(
        self,
        request: SyscallRequest,
        operation_id: OperationId,
        origin: CodeRunOperationOrigin,
    ) -> RecordedSyscallOutcome:
        if request.name == AWAIT_MESSAGE_REPLY:
            try:
                arguments = request.arguments
                anchor = (
                    arguments.get("message_id") if isinstance(arguments, dict) else None
                )
                if not isinstance(anchor, str):
                    raise PermissionError("Reply waiting requires a message id")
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
                        reason, origin, operation_id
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
            policy = await self._file_policy(
                await runtime.contexts.now(self.context_id)
            )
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
                    record = await source.resolve_record(resource.resource_id)
                    prepared[path] = (
                        resource.name,
                        record.media_type,
                        source.content(record),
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
                    reply = await runtime.contexts.read(
                        self.context_id,
                        partial(
                            self._taken_reply,
                            anchor=anchor,
                            origin=origin,
                            operation_id=operation_id,
                        ),
                    )
                if reply is not None:
                    return reply
                await subscription.receive()
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    def _taken_reply(
        self,
        rows: RowReader,
        *,
        anchor: MessageId,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject | None:
        """The reply this wait took, once somebody wrote one."""

        waiting = _live_call(rows, origin, operation_id)
        if rows.get(MESSAGE, str(anchor)) is None and not self._sent_by_this_agent(
            rows, anchor
        ):
            raise PermissionError(
                "A reply can be awaited only for a message this Agent posted or sent"
            )
        first = next(
            operation
            for operation in rows.where(OPERATION, "open", "1")
            if operation.request == waiting.request
            and isinstance(operation.origin, CodeRunOperationOrigin)
        )
        if first.operation_id != operation_id:
            raise PermissionError("Other code already awaits the reply to this message")
        reply = claimed_answer(rows, operation_id)
        if reply is None or not isinstance(reply.content, TextMessageContent):
            return None
        return {"message_id": reply.message_id, "text": reply.content.text}

    def _sent_by_this_agent(self, rows: RowReader, anchor: MessageId) -> bool:
        """Whether ``anchor`` is a message this Agent sent to an Agent below it."""

        return any(
            operation.request.name == ContextHostOperation.SEND.value
            and (receiver_id := call_target(operation)) is not None
            and sent_message_id(self.context_id, receiver_id, operation.operation_id)
            == anchor
            for operation in rows.where(OPERATION, "sent", str(anchor))
        )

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
            await runtime.configurations.require_context_access_held(self.context_id)

            def own(rows: ContextRows) -> ResolvedObject | Delegation | bool:
                _live_call(rows, origin, operation_id)
                return _own_object(rows, object_id) or is_opening_input(
                    rows, MessageId(object_id)
                )

            found = await runtime.contexts.read(self.context_id, own)
            if isinstance(found, ResolvedObject):
                return found
            if isinstance(found, Delegation):
                return await self._delegated_object(found)
            if found:
                # The opening is the input that made this Agent: its
                # instructions are what the first inference answers.
                object_id = str(self.context_id)
            if not is_short_object_id(object_id) or is_short_object_id(
                object_id, ObjectKind.AGENT
            ):
                try:
                    target = await runtime.contexts.now(ContextId(object_id))
                    if target.record.context_id != self.context_id:
                        runtime.contexts.require_available(target.record.context_id)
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
                    observation = await with_recorded_result(
                        await runtime.contexts.read(
                            target.record.context_id, context_read_observation
                        ),
                        runtime.contexts,
                    )
                    return ResolvedObject(
                        handle_type="AgentHandle",
                        fields=validate_json_object_projection(
                            observation.model_dump(mode="json"),
                            location="native AgentHandle observation",
                        ),
                    )
        raise LookupError(f"No object this Agent can reach has the id {object_id!r}")

    async def _delegated_object(self, delegated: Delegation) -> ResolvedObject:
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

        def current(rows: ContextRows) -> JsonObject | None:
            item = rows.get(WORK_ITEM, str(delegated.work_item_id))
            return (
                None
                if item is None
                else work_item_handle_data(rows, item, delegated=True)
            )

        try:
            held = await self.runtime.contexts.read(
                delegated.receiver_context_id, current
            )
        except (LookupError, ContextRuntimeUnavailableError):
            # The ledger row still names the item; a call through the Handle
            # states why its owner cannot serve.
            return ResolvedObject(handle_type="WorkItemHandle", fields=fields)
        return ResolvedObject(handle_type="WorkItemHandle", fields=held or fields)

    async def _read_context(
        self, origin: CodeRunOperationOrigin, operation_id: OperationId
    ) -> JsonObject:
        """The four lists this CodeRun's ``me.context`` starts from."""

        runtime = self.runtime
        # Empty for any Context but Personal: only it has Workspaces below it.
        workspaces = await workspace_readings(runtime, self.context_id)

        def view(rows: ContextRows) -> JsonObject:
            _live_call(rows, origin, operation_id)
            claim = rows.get(CODE_RUN_CLAIM, str(origin.claim_message_id))
            submission = (
                None if claim is None else rows.get(CODE_RUN, str(claim.code_run_id))
            )
            inference = (
                submission.inference_origin
                if submission is not None and submission.maintenance
                else None
            )
            return validate_json_object_projection(
                context_view(
                    rows,
                    maintenance_inference=None
                    if inference is None
                    else inference.operation_id,
                    now=runtime.clock(),
                    workspaces=workspaces,
                    timezone_name=settings.user_timezone,
                ).reading(),
                location="me.context",
            )

        async with runtime.coordinator.hold():
            settings = runtime.configurations.resident_configuration(
                self.context_id
            ).settings
            return await runtime.contexts.read(self.context_id, view)

    async def _request_maintenance(
        self,
        reason: str,
        origin: CodeRunOperationOrigin,
        operation_id: OperationId,
    ) -> JsonObject:
        runtime = self.runtime
        async with runtime.coordinator.hold():
            await runtime.contexts.read(
                self.context_id,
                lambda rows: _live_call(rows, origin, operation_id),
            )
        request_id = MessageId(
            derive_intent_digest("context.maintenance.request", str(operation_id))
        )
        await request_maintenance(
            runtime.contexts,
            context_id=self.context_id,
            request_id=request_id,
            reason=reason,
            occurred_at=runtime.clock(),
            deadline=LocalDeadline.idle_only(),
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
                    # This Agent is asked first: an end its own ledger holds is
                    # one the owner has committed by the time it is asked.
                    source, operation, delegations = await runtime.contexts.read(
                        self.context_id,
                        lambda rows: (
                            context_now(rows),
                            _live_call(rows, origin, operation_id),
                            _delegated_work(rows, request.work_item_id, operation_id),
                        ),
                    )
                    source_policy = await self._file_policy(source)
                    own = request.context_id == self.context_id
                    try:
                        target, item = await runtime.contexts.read(
                            request.context_id,
                            lambda rows: (
                                context_now(rows),
                                rows.get(WORK_ITEM, str(request.work_item_id)),
                            ),
                        )
                    except ContextNotFoundError:
                        raise PermissionError(
                            "WorkItem is unavailable in this Context"
                        ) from None
                    if item is None or item.context_id != request.context_id:
                        raise PermissionError("WorkItem is unavailable in this Context")
                    settling = (
                        None
                        if own or item.delegation is None
                        else delegations.get(item.delegation.delegation_id)
                    )
                    delegated = None if settling is None else settling.record
                    policy = (
                        source_policy
                        if own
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
                    if settling is not None:
                        outcome, claimed_input = settling.outcome, settling.claimed
                        if outcome is not None:
                            terminal = await runtime.contexts.read(
                                request.context_id,
                                partial(
                                    read_end,
                                    work_item_id=item.work_item_id,
                                    terminal_message_id=outcome.terminal_message_id,
                                ),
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
                            paths = await self._delivered_paths_held(source, outcome)
                            return {
                                **await runtime.contexts.read(
                                    request.context_id,
                                    partial(
                                        _delegated_item_value,
                                        item=item,
                                        terminal=terminal,
                                        paths=paths,
                                    ),
                                ),
                                **claimed_input,
                            }
                        if (
                            target.record.lifecycle is ContextLifecycle.CLOSED
                            and not item.phase.is_terminal
                        ):
                            raise PermissionError(OWNER_CLOSED_REASON)
                        # Nothing the owner has or awaits will end the item.
                        failed = await runtime.contexts.read(
                            request.context_id,
                            partial(
                                failure_leaving_open,
                                item=item,
                                definitions=runtime.contexts.message_definitions,
                            ),
                        )
                        if failed is not None:
                            raise PermissionError(owner_failed_reason(failed))
                    else:
                        if cursor is None:
                            if own:
                                if operation.request_position is None:
                                    raise PermissionError(
                                        "WorkItem wait has no committed request"
                                    )
                                cursor = operation.request_position
                            else:
                                cursor = target.position
                        terminal = await runtime.contexts.read(
                            request.context_id,
                            partial(_awaited_end, item=item, after=cursor),
                        )
                        if terminal is not None:
                            return {
                                **await runtime.contexts.read(
                                    request.context_id,
                                    partial(
                                        work_terminal_data,
                                        item=item,
                                        terminal=terminal,
                                    ),
                                ),
                            }
                    # An owner that failed never ends the item: say so, not wait.
                    runtime.contexts.require_available(request.context_id)
                while True:
                    changes = await subscription.receive()
                    if changes.unscoped or not relevant.isdisjoint(changes.contexts):
                        break
        finally:
            with CancelScope(shield=True):
                await subscription.aclose()

    async def _delivered_paths_held(
        self, source: ContextNow, outcome: DelegationOutcome
    ) -> tuple[str, ...]:
        """Write the files this end delivered below the Agent; return their paths."""

        if not outcome.attachments:
            return ()
        runtime = self.runtime
        root = runtime.authorities.filesystems.context_projection_held(
            await runtime.configurations.configuration_for_held(source)
        ).shared_root
        held = await runtime.contexts.read(
            self.context_id, partial(held_attachments, attachments=outcome.attachments)
        )
        await to_thread.run_sync(
            partial(
                materialize_attachments,
                held,
                instance_root=runtime.instance_root,
                context_id=self.context_id,
                private_root=root,
            )
        )
        return tuple(
            item.path
            for item in projected_attachments(outcome.attachments, private_root=root)
        )

    async def _worker_policy(
        self,
        target: ContextNow,
        delegated: Delegation | None,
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


def _has_open_call(rows: RowReader) -> bool:
    return bool(rows.page(OPERATION, RowPage(lookup=("open", "1"), limit=1)))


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
        publication_failures: NamespaceGenerationObservation,
        contexts: ContextSupervisor,
        owner: ContextId,
        value_limit: int,
        is_current: Callable[[ContextNow], Awaitable[bool]],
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
        self._publication_failures = publication_failures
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
                    head = await self._contexts.read(
                        self._owner, lambda rows: rows.get(NAMESPACE, "singleton")
                    )
                    command_id = code_run_settlement_command_id(claim.claim_id)
                    try:
                        reference, manifest = await self._publication.publish(
                            self._process.dump_current_task_namespace,
                            owner=NamespaceCodeRunOwner(claim_id=claim.claim_id),
                            command_id=command_id,
                            terminal_message_id=derive_message_id(command_id, 0),
                        )
                    except Exception as error:
                        self._publication_failures.publish(
                            error,
                            context_id=self._owner,
                            code_run_id=claim.code_run_id,
                            origin=origin,
                        )
                        raise
                    bindings = manifest.handle_bindings
                    settlement = settlement.model_copy(
                        update={
                            "namespace_commit": NamespaceGenerationCommit(
                                generation=reference, predecessor=head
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

    async def is_current(self, state: ContextNow) -> bool:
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
        package = runtime.plugins.exact_pinned_package(runtime.catalog, binding)
        for scope in (ArtifactCopyScope.CONTEXT, ArtifactCopyScope.RUN):
            materialize_pinned_plugin_artifacts(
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
    running: RunningEffects = field(default_factory=RunningEffects)

    async def workspace_routes(
        self, personal_id: ContextId
    ) -> tuple[WorkspaceReading, ...]:
        return await workspace_readings(self.runtime, personal_id)

    async def changed_sources(self, state: ContextNow) -> tuple[ChangedSource, ...]:
        """The sources behind this Context's entries that changed since."""

        return await changed_context_sources(self.runtime, state)

    async def continue_calls(self, context_id: ContextId) -> None:
        """Finish the calls a person decided on after their code had ended.

        Each call goes on once under the flags of the request whose code made
        it, and meets every check of its effect again. No process is started:
        the Host reads what the call names.
        """

        runtime = self.runtime
        waiting = await runtime.contexts.read(
            context_id,
            lambda rows: tuple(
                operation
                for operation in calls_left_by_code(rows)
                if approval_verdict(rows, operation) is not AuthorizationVerdict.PENDING
                or not resume_allowed(rows, operation)
            ),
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
            await self._effects(
                ContextCodeEffects(
                    runtime,
                    context_id,
                    files,
                    self.conversations,
                    downloads,
                    self.running,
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

    def _effects(
        self,
        effects: ContextCodeEffects,
        registry: PluginRegistry,
        values: FilesystemPythonValueRepository,
    ) -> ContextEffects:
        """The calls of this Context's code, whether or not it still runs."""

        runtime = self.runtime
        return ContextEffects(
            context_id=effects.context_id,
            contexts=runtime.contexts,
            running=self.running,
            carry_out=effects,
            registry=registry,
            grants=runtime.approval_grants,
            values=values,
            clock=runtime.clock,
        )

    def owns(self, context_id: ContextId, operation_id: OperationId) -> bool:
        return self.running.owns(context_id, operation_id) or self.downloads.owns(
            context_id, operation_id
        )

    async def release_context(self, context_id: ContextId) -> None:
        await self.running.release_context(context_id)
        await self.downloads.release_context(context_id)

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
            security, _limited = await runtime.contexts.read(
                owner, partial(code_call_flags, operation_id=operation_id)
            )
            return CodeRunOperations(
                factory=runtime.operations(
                    im=await runtime.im_operations(owner),
                    im_admission=await runtime.im_admission(owner),
                ),
                context_id=owner,
                security=security,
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
            state = await runtime.contexts.now(owner)
            security, _limited = await runtime.contexts.read(
                owner,
                partial(submitted_flags, code_run_id=first_submission.code_run_id),
            )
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
                builtin_module_specs=registry.sandbox_modules(tool_docs.tool_specs),
                top_level_tool_specs=registry.sandbox_top_level_tools(
                    tool_docs.tool_specs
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
            self._effects(
                ContextCodeEffects(
                    runtime,
                    owner,
                    ManagedPublicationFileSource(process, filesystem),
                    self.conversations,
                    downloads,
                    self.running,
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
            keep = runtime.bootstrap.runtime.residency.namespace_generation_keep
            lineage = await runtime.contexts.read(
                owner, partial(namespace_lineage, keep=keep)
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
                    authorities=recorded_handle_authorities(runtime.contexts, owner),
                    resource_authority_index=selected.resource_authority_index,
                    context_id=owner,
                    chain=contribution_owner_chain(
                        context_lineage=tuple(
                            node.context_id for node in policy.lineage.nodes
                        )
                    ),
                )
                losses = await process.restore_current_task_namespace(
                    encode_namespace_restore(generation, handles=recovery.handles)
                )
                restore_notes = namespace_restore_notes(
                    lineage,
                    stored,
                    generation,
                    recovery.report,
                    losses=losses,
                )
            user_timezone = configuration.settings.user_timezone
            mcp_ahead = _mcp_to_connect_ahead(runtime, configuration, registry)

            async def context_binding() -> CodeRunContextBinding:
                nonlocal mcp_ahead
                ahead, mcp_ahead = mcp_ahead, {}

                def binding(rows: ContextRows) -> CodeRunContextBinding:
                    # The Context's first CodeRun connects them; its Handles stay.
                    first = not rows.page(CODE_RUN_SETTLEMENT, RowPage(limit=1))
                    return code_run_context_binding(
                        rows,
                        workspace=filesystem.workdir,
                        agentdir=filesystem.shared_root,
                        userdir=filesystem.user_root,
                        user_timezone=user_timezone,
                        threshold_bytes=runtime.security.write_capture_threshold_bytes,
                        connect_mcp=ahead if first else {},
                    )

                return await runtime.contexts.read(owner, binding)

            async def started_as_now(state: ContextNow) -> bool:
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
                    current = await runtime.configurations.runtime_file_policy(
                        await runtime.contexts.now(owner)
                    )
                    flags, reason = await runtime.contexts.read(
                        owner,
                        partial(submitted_flags, code_run_id=submission.code_run_id),
                    )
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
                    state = await runtime.contexts.now(owner)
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
                    state = await runtime.contexts.now(owner)
                    if state.record.lifecycle is not ContextLifecycle.OPEN:
                        # A closing Context ends its sessions with its close,
                        # and its File permissions are no longer read.
                        return
                    # A cancelled sandbox wait does not cancel its Host syscall.
                    # Any unsettled plugin operation could still acquire a session.
                    if await runtime.contexts.read(owner, _has_open_call):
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
                lineage = await runtime.contexts.read(
                    owner, partial(namespace_lineage, keep=keep)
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
                NamespaceGenerationObservation(runtime.diagnostics, runtime.clock),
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
