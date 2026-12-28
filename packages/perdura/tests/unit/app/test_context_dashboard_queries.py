"""Native navigation reads retain exact ownership and unavailable sources."""

import gc
import weakref
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import anyio
import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import SOURCE
from helpers.dashboard_queries import dashboard_queries
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.held_contexts import HeldContext, StatedFacts
from helpers.histories_on_rows import (
    DashboardReads,
    Workspaces,
    open_worked_context,
)
from helpers.message_sends import message_send
from helpers.work_rows import queued_inference
from helpers.workspace_folders import workspace_folder_policy
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.observability import ContextUnavailableCause
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    FileEventSource,
    SubscriptionId,
    TimerAtSource,
    WebhookEventSource,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.plugin.provider_usage import ProviderErrorCode, UsageMetrics
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import SubmittedResource
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_actor_access import (
    ContextNotFoundError,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_settings_use_cases import ContextSettingsRuntime
from perdura.app.context_use_cases import ContextUseCases
from perdura.app.directory_rows import failed_owner_alerts
from perdura.contracts.dashboard.contexts import (
    DashboardContextRequestView,
    DashboardContextResultView,
)
from perdura.contracts.dashboard.inferences import DashboardInferenceFailureCause
from perdura.kernel.actor.log_advance import LogAdvanceHub
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import (
    CodeRunRecord,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.events.models import (
    EventSubscriptionRecord,
    HeldSubscription,
)
from perdura.kernel.context.messages import ContextOpened
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    ContextTransaction,
    context_record,
)
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.context.work.records import (
    WorkClock,
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkResultHead,
)
from perdura.kernel.delivery.models import DeliveryError, DeliveryErrorCategory
from perdura.kernel.execution.models import (
    ErrorCategory,
    ModelRequestFailure,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    ResourceId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    WorkItemId,
)


def call():
    return BoundaryCallContext(
        request_id=RequestId("read"),
        principal_id=PrincipalId("reader"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


def _result_body() -> ResourceRecord:
    digest = ResourceDigest("a" * 64)
    return ResourceRecord(
        resource_id=ResourceId("result-body"),
        digest=digest,
        size=ByteCount(12),
        media_type=MediaType("text/markdown"),
        locator=canonical_resource_locator(digest),
    )


class _Facts(StatedFacts):
    def __init__(self, fact: Callable[[MessageId], Message]) -> None:
        super().__init__()
        self._fact = fact

    def message(self, message_id: MessageId) -> PositionedMessage:
        return LogPosition(1), SchemaVersion(1), self._fact(message_id)


class ReadPort:
    """One Context of rows held in memory, built anew at each read of it."""

    def __init__(self, title: str | None = "Current title"):
        self.title = title
        self.owner = ContextId("personal")
        self.unavailable = False
        self.denied = False
        self.foreign = False
        self.position = LogPosition(1)
        self.cards: tuple[PostedCommunicationMessage, ...] = ()

    def record(self, context_id: ContextId) -> ContextRecord:
        return ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title=self.title,
            instructions="Current goal",
        )

    def rows(self, tx: ContextTransaction) -> None:
        """What a test states in the Context besides who it is."""

    def held(self, context_id: ContextId) -> HeldContext:
        if self.unavailable:
            raise ContextRuntimeUnavailableError(context_id)
        held = HeldContext(
            self.record(ContextId("foreign") if self.foreign else context_id)
        )
        held.write(self.rows)
        return held

    async def read(self, call, context_id, question):
        return self.held(context_id).ask(
            question, position=self.position, facts=_Facts(self.fact)
        )

    async def directory(self, call):
        if self.denied:
            raise PermissionError("Access denied")
        return ContextDirectory(
            personal_context_id=self.owner,
            entries=(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=self.owner,
                        parent_context_id=None,
                        layer=AgentRole.PERSONAL,
                        operation_id=OperationId("create"),
                        title="Original",
                        instructions="Original goal",
                        initial_responsible=responsible_descriptor(self.owner),
                        initial_declarations=ContextDeclarations(
                            settings=ExecutionSettings(user_timezone="UTC")
                        ),
                        parent_endpoint=None,
                    ),
                    provisioning_message_id=MessageId("provisioned"),
                    phase=ContextProvisioningPhase.READY,
                    opened_message_id=MessageId("opened"),
                ),
            ),
        )

    async def applications(self, call, state, run_id=None):
        return ()

    async def pending_requests(self, call, context_id):
        return self.cards

    async def receipt_positions(self, call, context_id, through, identities):
        return 0, {}

    async def workspace_folder(self, call, context_id):
        return None

    async def stored_title(self, call, context_id):
        return None

    async def stored_alerts(self, call, context_id):
        return ()

    async def command_receipt(self, call, context_id, command_id):
        return None

    def fact(self, message_id):
        """The Message the log of every Context here holds under this id."""

        raise LookupError(message_id)

    @asynccontextmanager
    async def reading(self, context_id):
        yield

    async def own_applications(self, call, lineage):
        return ()

    async def resource(self, call, context_id, resource_id):
        raise LookupError(resource_id)


def _card(
    message_id: str,
    context_id: ContextId,
    *,
    run_id: str,
    request: ApprovalRequest | ConfirmationRequest,
    at: float,
    channel: str,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(message_id),
        channel_id=ChannelId(channel),
        sender_endpoint_id=context_endpoint_id(context_id),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=context_id,
            run_id=RunId(run_id),
            request=request,
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(at),
        origin=None,
    )


def _confirmation(title: str, body: str) -> ConfirmationRequest:
    return ConfirmationRequest(
        intent=InteractionIntent.CONFIRMATION, title=title, body=body
    )


def _completion(work: str, title: str, message_id: str, at: float) -> Message:
    """The fact by which a released WorkItem delivered one result."""

    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=parse_message_name("work.completed"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("context"),
            ),
            at=OccurredAt(at),
        ),
        data=WorkCompleted(
            work_item_id=WorkItemId(work),
            result=WorkResultVersion(
                version=1,
                goal="Publish a result",
                done_when=None,
                title=title,
                resources=(
                    SubmittedResource(
                        resource_id=ResourceId("result-body"), name="result.md"
                    ),
                ),
            ),
        ),
    )


def _delivering(work: str, *heads: tuple[str, float]) -> WorkItemRecord:
    """A completed WorkItem and the versions it delivered, the latest last."""

    return WorkItemRecord(
        context_id=ContextId("personal"),
        work_item_id=WorkItemId(work),
        goal="Publish a result",
        phase=WorkPhase.COMPLETED,
        results=tuple(
            WorkResultHead(
                version=number,
                message_id=MessageId(identity),
                title=identity,
                completed_at=OccurredAt(at),
                file_count=1,
                files=("result.md",),
            )
            for number, (identity, at) in enumerate(heads, start=1)
        ),
    )


def _inference(
    name: str,
    phase: InferencePhase,
    *,
    settled: float = 2.0,
    failure: RunFailure | None = None,
    **fields: object,
) -> InferenceAdmission:
    return queued_inference(
        name,
        context_id=ContextId("personal"),
        lifecycle=InferenceLifecycle(
            phase=phase,
            settled_at=OccurredAt(settled),
            terminal_message_id=MessageId(f"{name}-ended"),
            failure=failure,
        ),
        **fields,
    )


def _failure(
    summary: str,
    *,
    category: ErrorCategory = ErrorCategory.UNKNOWN,
    model_failure: ModelRequestFailure | None = None,
    limit: RunLimit | None = None,
) -> RunFailure:
    return RunFailure(
        category=category,
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=summary,
        exit_code=1,
        model_failure=model_failure,
        limit=limit,
    )


class InferencePort(ReadPort):
    """A Context that admitted these Inferences, the earliest first."""

    def __init__(self, *inferences: InferenceAdmission) -> None:
        super().__init__()
        self.inferences = inferences

    def rows(self, tx: ContextTransaction) -> None:
        tx.put(*self.inferences)


@pytest.mark.anyio
async def test_creation_time_comes_from_the_exact_opened_fact():
    class OpenedReads(ReadPort):
        def record(self, context_id):
            return (
                super()
                .record(context_id)
                .model_copy(update={"opened_message_id": MessageId("actual-open")})
            )

        def fact(self, message_id):
            assert message_id == MessageId("actual-open")
            return Message(
                meta=MessageMeta(
                    id=message_id,
                    name=parse_message_name("context.opened"),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=RuntimeComponentId("context"),
                    ),
                    at=OccurredAt(4),
                ),
                data=ContextOpened(
                    context_id=self.owner,
                    provisioning_message_id=MessageId("provisioned"),
                    responsible_endpoint_id=context_endpoint_id(self.owner),
                ),
            )

    port = OpenedReads()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    directory = await queries.directory(call())
    assert directory.items[0].created_at == OccurredAt(4)
    assert directory.items[0].latest_activity_at is None


@pytest.mark.anyio
async def test_directory_projects_the_latest_activity_from_canonical_facts(tmp_path):
    context = await open_worked_context(
        tmp_path / "activity.db", context_id=ContextId("personal")
    )
    port = Workspaces(context.store)
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(1_000),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(1_000)),
    )

    async def recorded() -> dict[str, CodeRunRecord]:
        return await context.store.read(
            lambda rows: {
                str(row.code_run_id): row for row in rows.all(CODE_RUN_RECORD)
            }
        )

    await context.ends(await context.runs("settled"))
    settled_at = (await recorded())["settled"].settled_at
    settled_only = await queries.directory(call())
    assert settled_only.items[0].latest_activity_at == settled_at
    await context.runs("active")
    started_at = (await recorded())["active"].submitted_at
    assert settled_at is not None and started_at is not None
    assert started_at > settled_at
    directory = await queries.directory(call())
    assert directory.items[0].latest_activity_at == started_at
    await context.close()


@pytest.mark.anyio
async def test_directory_uses_current_metadata_and_reports_unavailable_without_old_title():
    port = ReadPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    current = await queries.directory(call())
    assert current.items[0].title == "Current title"
    assert current.items[0].pending_request_count == 0
    assert current.items[0].failed_inference_count == 0
    assert current.items[0].active_work_item_count == 0
    assert current.items[0].result_head_count == 0
    assert current.items[0].contextual_preview is None
    port.unavailable = True
    unavailable = await queries.directory(call())
    assert unavailable.items[0].availability.value == "unavailable"
    assert unavailable.items[0].title is None
    assert unavailable.items[0].pending_request_count is None
    assert unavailable.items[0].failed_inference_count is None
    assert unavailable.items[0].active_work_item_count is None
    assert unavailable.items[0].result_head_count is None
    assert unavailable.items[0].contextual_preview is None


@pytest.mark.anyio
@pytest.mark.parametrize("failed_read", ("pending", "result", "created"))
async def test_directory_keeps_siblings_when_owner_becomes_unavailable_during_projection(
    failed_read: str,
):
    class LateUnavailablePort(ReadPort):
        async def directory(self, call):
            directory = await super().directory(call)
            original = directory.entries[0]
            sibling = original.model_copy(
                update={
                    "intent": original.intent.model_copy(
                        update={
                            "context_id": ContextId("healthy-sibling"),
                            "operation_id": OperationId("create-sibling"),
                        }
                    )
                }
            )
            return directory.model_copy(update={"entries": (original, sibling)})

        def record(self, context_id):
            record = super().record(context_id)
            if context_id != self.owner or failed_read != "created":
                return record
            return record.model_copy(update={"opened_message_id": MessageId("opened")})

        def rows(self, tx):
            owner = tx.context.context_id
            if owner == self.owner and failed_read == "result":
                tx.put(_delivering("result-work", ("submitted", 1)), _result_body())

        async def pending_requests(self, call, context_id):
            if failed_read == "pending" and context_id == self.owner:
                raise ContextRuntimeUnavailableError(self.owner)
            return ()

        def fact(self, message_id):
            raise ContextRuntimeUnavailableError(self.owner)

    port = LateUnavailablePort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    unavailable, healthy = (await queries.directory(call())).items
    assert unavailable.context_id == port.owner
    assert unavailable.availability.value == "unavailable"
    assert unavailable.result_head_count is None
    assert unavailable.active_work_item_count is None
    assert unavailable.contextual_preview is None
    assert healthy.context_id == ContextId("healthy-sibling")
    assert healthy.availability.value == "available"
    assert healthy.result_head_count == 0
    assert healthy.active_work_item_count == 0
    attention = await queries.attention(call())
    assert attention.sources == (unavailable, healthy)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "refusal", (PermissionError, ValueError, LookupError, FileNotFoundError)
)
async def test_directory_does_not_hide_projection_refusals(refusal: type[Exception]):
    class RefusedReadPort(ReadPort):
        def rows(self, tx):
            tx.put(_delivering("result-work", ("submitted", 1)), _result_body())

        def fact(self, message_id):
            raise refusal("Canonical projection refused")

    port = RefusedReadPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    with pytest.raises(refusal):
        await queries.directory(call())


@pytest.mark.anyio
async def test_directory_counts_current_work_and_heads_and_previews_latest_result():
    delivered = (("draft", 1), ("latest", 9))
    messages = {
        MessageId(identity): _completion(work, identity, identity, at)
        for work, identity, at in (
            ("result-work", "draft", 1),
            ("result-work", "latest", 9),
            ("other-work", "other", 3),
        )
    }
    # The series of one result counts once, by its latest version.
    messages[MessageId("latest")] = messages[MessageId("latest")].model_copy(
        update={
            "data": messages[MessageId("latest")].data.model_copy(
                update={
                    "result": messages[MessageId("latest")].data.result.model_copy(
                        update={"version": 2}
                    )
                }
            )
        }
    )

    class PublicationPort(ReadPort):
        def rows(self, tx):
            tx.put(
                _delivering("result-work", *delivered),
                _delivering("other-work", ("other", 3)),
                _result_body(),
                *(
                    WorkItemRecord(
                        context_id=tx.context.context_id,
                        work_item_id=WorkItemId(phase.value),
                        goal=phase.value,
                        phase=phase,
                    )
                    for phase in WorkPhase
                ),
            )

        def fact(self, message_id):
            return messages[message_id]

    port = PublicationPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    (item,) = (await queries.directory(call())).items
    assert item.active_work_item_count == 1
    assert item.result_head_count == 2
    assert isinstance(item.contextual_preview, DashboardContextResultView)
    assert item.contextual_preview.result_id == MessageId("latest")
    assert item.contextual_preview.version == 2
    assert item.contextual_preview.committed_at == OccurredAt(9)
    port.cards = tuple(
        _card(
            identity,
            port.owner,
            run_id="request-owner",
            request=_confirmation(identity, "Decide the next action"),
            at=5,
            channel="decision-channel",
        )
        for identity in ("z-decision", "a-decision")
    )
    port.position = LogPosition(2)
    (with_decision,) = (await queries.directory(call())).items
    assert with_decision.pending_request_count == 2
    assert with_decision.result_head_count == 2
    assert isinstance(with_decision.contextual_preview, DashboardContextRequestView)
    assert with_decision.contextual_preview.message_id == MessageId("a-decision")
    assert with_decision.contextual_preview.channel_id == ChannelId("decision-channel")
    attention = await queries.attention(call())
    assert attention.sources == (with_decision,)
    assert {item.result_id for item in attention.submissions} == {
        MessageId("latest"),
        MessageId("other"),
    }
    assert attention.sources[0].contextual_preview in attention.pending_requests


@pytest.mark.anyio
async def test_a_foreign_or_absent_execution_is_refused():
    port = ReadPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    with pytest.raises(LookupError):
        await queries.inference(call(), port.owner, RunId("absent"))
    port.foreign = True
    with pytest.raises(ValueError, match="another Context"):
        await queries.inference(call(), port.owner, RunId("absent"))
    port.denied = True
    with pytest.raises(PermissionError):
        await queries.directory(call())


@pytest.mark.anyio
async def test_a_run_reads_the_configuration_it_was_admitted_with(tmp_path):
    context = await open_worked_context(
        tmp_path / "configuration.db", context_id=ContextId("personal")
    )
    port = DashboardReads(context.store)
    owner = context.store.context_id

    async def set_timezone(zone: str) -> int:
        record = await context.store.read(context_record)
        await context.happens(
            CHANGE_CONTEXT_SETTINGS,
            ChangeContextSettings(
                context_id=owner,
                expected_revision=record.revision,
                settings=ExecutionSettings(user_timezone=zone),
                message_id=MessageId(zone),
                occurred_at=OccurredAt(context.time),
                source=SOURCE,
            ),
        )
        return (await context.store.read(context_record)).revision

    admitted_revision = await set_timezone("UTC")
    inference = await context.answers(await context.hears("job"))
    assert await set_timezone("Asia/Tokyo") > admitted_revision
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(1_000),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(1_000)),
    )
    address = inference_public_id(inference.origin)
    empty = await queries.inference(call(), owner, address)
    assert empty.code_run_count == 0
    await context.runs("opaque", inference)
    detail = await queries.inference(call(), owner, address)
    assert detail.configuration.settings.user_timezone == "UTC"
    assert detail.configuration.lineage[0].revision == admitted_revision
    assert detail.code_run_count == 1
    await context.close()


@pytest.mark.anyio
async def test_progress_reads_recorded_work_dependencies_without_inventing_a_plan():
    class WorkPort(ReadPort):
        populated = False

        def rows(self, tx):
            if not self.populated:
                return
            owner = tx.context.context_id
            tx.put(
                WorkItemRecord(
                    context_id=owner,
                    work_item_id=WorkItemId("read"),
                    goal="Read sources",
                    phase=WorkPhase.COMPLETED,
                ),
                WorkItemRecord(
                    context_id=owner,
                    work_item_id=WorkItemId("compare"),
                    goal="Compare sources",
                    refs=(WorkRef(message_id=MessageId("source-fact")),),
                ),
            )

    port = WorkPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    empty = await queries.progress(call(), port.owner)
    assert empty.plan_counts is None
    port.populated = True
    recorded = await queries.progress(call(), port.owner)
    assert recorded.plan_counts.total == 2
    assert recorded.plan_counts.completed == 1
    assert recorded.work_items[0].goal == "Read sources"
    detail = await queries.work_item(call(), port.owner, WorkItemId("compare"))
    assert detail.evidence[0].message_id == MessageId("source-fact")
    assert detail.evidence[0].preview is None
    assert detail.code_runs == ()
    with pytest.raises(LookupError):
        await queries.work_item(call(), port.owner, WorkItemId("missing"))


@pytest.mark.anyio
async def test_attention_reports_unavailable_source_without_treating_it_as_empty():
    port = ReadPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    available = await queries.attention(call())
    assert available.sources[0].title == "Current title"
    assert available.pending_requests == ()
    port.unavailable = True
    unavailable = await queries.attention(call())
    assert unavailable.sources[0].availability.value == "unavailable"
    assert unavailable.sources[0].unavailable_reason
    assert unavailable.sources[0].pending_request_count is None
    assert unavailable.sources[0].failed_inference_count is None
    port.denied = True
    with pytest.raises(PermissionError):
        await queries.attention(call())


@pytest.mark.anyio
async def test_attention_reads_unclaimed_failed_sends_after_owner_failure():
    class FailedOwner(ReadPort):
        async def stored_alerts(self, call, context_id):
            held = HeldContext(self.record(context_id))
            held.write(
                lambda tx: tx.put(
                    PostedCommunicationMessage(
                        message_id=MessageId("report"),
                        channel_id=ChannelId("room"),
                        sender_endpoint_id=context_endpoint_id(context_id),
                        content=TextMessageContent(
                            kind=MessageContentKind.TEXT, text="Report"
                        ),
                        occurred_at=OccurredAt(1),
                        attachments=(),
                        reply_to=None,
                        origin=None,
                        code_run_id="code",
                    ),
                    message_send(
                        "report",
                        context_id=context_id,
                        error=DeliveryError(
                            category=DeliveryErrorCategory.PROVIDER_REJECTION,
                            detail="closed",
                        ),
                    ),
                )
            )
            return held.ask(
                failed_owner_alerts, position=self.position, facts=_Facts(self.fact)
            )

    port = FailedOwner()
    port.unavailable = True
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    attention = await queries.attention(call())
    assert attention.sources[0].availability.value == "unavailable"
    (alert,) = attention.alerts
    assert alert.message_id == "report" and alert.delivery_failed


@pytest.mark.anyio
async def test_attention_keeps_only_the_latest_outstanding_failure():
    earlier = _inference("earlier", InferencePhase.FAILED, failure=_failure("Early"))
    port = InferencePort(
        earlier,
        _inference("latest", InferencePhase.FAILED, failure=_failure("Late")),
    )
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    outstanding = await queries.attention(call())
    assert [run.inference_id for run in outstanding.failed_inferences] == [
        inference_public_id(port.inferences[1].origin)
    ]
    assert outstanding.sources[0].failed_inference_count == 1
    port.inferences = (earlier, _inference("latest", InferencePhase.SUCCEEDED))
    port.position = LogPosition(2)
    recovered = await queries.attention(call())
    assert recovered.failed_inferences == ()
    assert recovered.sources[0].failed_inference_count == 0


@pytest.mark.anyio
async def test_a_page_reads_what_to_mask_once_after_all_its_rows():
    class SeveralFailed(InferencePort):
        read_since_mask = 0

        async def directory(self, call):
            (entry,) = (await super().directory(call)).entries
            return ContextDirectory(
                personal_context_id=self.owner,
                entries=(
                    entry,
                    *(
                        entry.model_copy(
                            update={
                                "intent": entry.intent.model_copy(
                                    update={
                                        "context_id": ContextId(name),
                                        "parent_context_id": self.owner,
                                        "layer": AgentRole.WORKSPACE,
                                        "operation_id": OperationId(f"create-{name}"),
                                    }
                                ),
                                "provisioning_message_id": MessageId(f"made-{name}"),
                                "opened_message_id": MessageId(f"opened-{name}"),
                            }
                        )
                        for name in ("second", "third")
                    ),
                ),
            )

        async def read(self, call, context_id, question):
            self.read_since_mask += 1
            return await super().read(call, context_id, question)

    port = SeveralFailed(
        _inference("run", InferencePhase.FAILED, failure=_failure("said a-value"))
    )
    asked = 0

    async def mask():
        nonlocal asked
        asked += 1
        port.read_since_mask = 0
        return lambda text: text.replace("a-value", "<masked>")

    queries = dashboard_queries(port, clock=lambda: OccurredAt(10), failure_mask=mask)
    for page, listed_contexts in ((queries.directory, 3), (queries.workspaces, 2)):
        asked = 0
        listed = await page(call())
        assert [item.latest_inference.failure for item in listed.items] == [
            "said <masked>"
        ] * listed_contexts
        assert (asked, port.read_since_mask) == (1, 0)
    asked = 0
    outstanding = await queries.attention(call())
    assert {run.failure for run in outstanding.failed_inferences} == {"said <masked>"}
    assert (asked, port.read_since_mask) == (1, 0)


@pytest.mark.anyio
async def test_a_failure_that_ends_while_the_mask_is_read_waits_for_the_next_page():
    port = InferencePort(
        _inference("run", InferencePhase.FAILED, failure=_failure("said a-value"))
    )
    stored = ["a-value"]

    async def mask():
        known = tuple(stored)
        if len(known) == 1:
            stored.append("new-value")
            port.inferences = (
                *port.inferences,
                _inference(
                    "next", InferencePhase.FAILED, failure=_failure("said new-value")
                ),
            )

        def masked(text: str) -> str:
            for value in known:
                text = text.replace(value, "<masked>")
            return text

        return masked

    queries = dashboard_queries(port, clock=lambda: OccurredAt(10), failure_mask=mask)
    for count in (1, 2):
        listed = await queries.inferences(call(), ContextId("personal"))
        assert [item.failure for item in listed.items] == ["said <masked>"] * count


@pytest.mark.anyio
async def test_attention_states_why_released_work_stopped():
    port = InferencePort(
        _inference(
            "failed",
            InferencePhase.FAILED,
            failure=_failure("The model provider rejected the credentials."),
        )
    )
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    outstanding = await queries.attention(call())
    assert [run.failure for run in outstanding.failed_inferences] == [
        "The model provider rejected the credentials."
    ]
    assert [run.failure_cause for run in outstanding.failed_inferences] == [
        DashboardInferenceFailureCause.RUNTIME_FAULT
    ]


@pytest.mark.parametrize(
    ("category", "model_failure", "limit", "cause"),
    [
        (
            ErrorCategory.SANDBOX_FAILED,
            None,
            RunLimit.NO_PROGRESS,
            DashboardInferenceFailureCause.LIMIT_REACHED,
        ),
        (
            ErrorCategory.EXECUTION_FAILED,
            ModelRequestFailure(code=ProviderErrorCode.AUTHENTICATION_FAILED),
            None,
            DashboardInferenceFailureCause.MODEL_REQUEST_FAILED,
        ),
        (
            ErrorCategory.SANDBOX_FAILED,
            None,
            None,
            DashboardInferenceFailureCause.ENVIRONMENT_FAILED,
        ),
        (
            ErrorCategory.RESOURCE_EXHAUSTED,
            None,
            None,
            DashboardInferenceFailureCause.RUNTIME_FAULT,
        ),
    ],
)
@pytest.mark.anyio
async def test_a_failure_cause_follows_its_recorded_limit_and_category(
    category: ErrorCategory,
    model_failure: ModelRequestFailure | None,
    limit: RunLimit | None,
    cause: DashboardInferenceFailureCause,
) -> None:
    port = InferencePort(
        _inference(
            "failed",
            InferencePhase.FAILED,
            failure=_failure(
                "It stopped.",
                category=category,
                model_failure=model_failure,
                limit=limit,
            ),
        )
    )
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    (row,) = (await queries.inferences(call(), port.owner)).items
    assert row.failure_cause is cause


@pytest.mark.anyio
async def test_row_reuse_rechecks_pending_dependencies_outside_its_own_cursor():
    class DependentPort(ReadPort):
        answerable = True
        dependency_available = True

        async def pending_requests(self, call, context_id):
            if not self.dependency_available:
                raise ContextRuntimeUnavailableError(ContextId("external-owner"))
            external = _card(
                "external-request",
                ContextId("external-owner"),
                run_id="external-run",
                request=_confirmation(
                    "Continue external work", "Confirm the next part"
                ),
                at=4,
                channel="shared-channel",
            )
            return (external,) if self.answerable else ()

    port = DependentPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    initial = await queries.directory(call())
    assert initial.items[0].pending_request_count == 1
    port.answerable = False
    settled = await queries.attention(call())
    assert settled.sources[0].cursor == initial.items[0].cursor
    assert settled.sources[0].pending_request_count == 0
    assert settled.pending_requests == ()
    port.dependency_available = False
    unavailable = await queries.directory(call())
    assert unavailable.items[0].availability.value == "unavailable"
    port.dependency_available = True
    restored = await queries.directory(call())
    assert restored.items[0].availability.value == "available"
    port.denied = True
    with pytest.raises(PermissionError):
        await queries.directory(call())


@pytest.mark.anyio
async def test_a_dropped_history_is_freed_after_one_more_read():
    """A history given back at the same log position is not kept by any page."""

    class DroppingPort(ReadPort):
        def __init__(self) -> None:
            super().__init__()
            self.given: list[weakref.ref[HeldContext]] = []

        async def read(self, call, context_id, question):
            held = self.held(context_id)
            self.given.append(weakref.ref(held))
            return held.ask(question)

    port = DroppingPort()
    queries = dashboard_queries(port, clock=lambda: OccurredAt(10))
    first = await queries.directory(call())
    await queries.attention(call())
    earlier = tuple(port.given)
    assert earlier
    port.title = "Title after the history was dropped"
    again = await queries.directory(call())
    assert again.items[0].cursor == first.items[0].cursor
    assert again.items[0].title == "Title after the history was dropped"
    gc.collect()
    assert [held for held in earlier if held() is not None] == []


@pytest.mark.anyio
async def test_progress_uses_actual_event_status_and_pending_schedule(tmp_path):
    proof = prepared_host_watch_source(tmp_path)

    class EventPort(ReadPort):
        def rows(self, tx):
            context_id = tx.context.context_id
            active = EventSubscriptionRecord(
                subscription=HeldSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("watch"),
                    owner_context_id=context_id,
                    source=TimerAtSource(fire_at=50),
                ),
                registered_message_id=MessageId("watch-registered"),
                registered_at=OccurredAt(1.0),
                due_at=OccurredAt(50),
            )
            exhausted = EventSubscriptionRecord(
                subscription=HeldSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("spent"),
                    owner_context_id=context_id,
                    source=TimerAtSource(fire_at=20),
                ),
                registered_message_id=MessageId("spent-registered"),
                registered_at=OccurredAt(1.0),
                fire_count=1,
            )
            webhook = EventSubscriptionRecord(
                subscription=HeldSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("webhook"),
                    owner_context_id=context_id,
                    source=WebhookEventSource(endpoint_id="incoming"),
                ),
                registered_message_id=MessageId("webhook-registered"),
                registered_at=OccurredAt(1.0),
                fire_count=2,
            )
            watched = EventSubscriptionRecord(
                subscription=HeldSubscription(
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("files"),
                    registered_by_run_id=RunId("file-registration"),
                    filesystem_source=proof,
                    owner_context_id=context_id,
                    source=FileEventSource(paths=("watched",)),
                ),
                registered_message_id=MessageId("files-registered"),
                registered_at=OccurredAt(1.0),
            )
            cancelled = EventSubscriptionRecord(
                subscription=HeldSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("cancelled"),
                    owner_context_id=context_id,
                    source=TimerAtSource(fire_at=60),
                ),
                registered_message_id=MessageId("cancelled-registered"),
                registered_at=OccurredAt(1.0),
                due_at=OccurredAt(60),
                cancelled=True,
            )
            tx.put(
                active,
                exhausted,
                webhook,
                watched,
                cancelled,
            )

    port = EventPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    progress = await queries.progress(call(), port.owner)
    assert len(progress.continuation_conditions) == 3
    conditions = {row.event_id: row for row in progress.continuation_conditions}
    condition = conditions[SubscriptionId("watch")]
    assert condition.source_message_id == MessageId("watch-registered")
    assert condition.next_fire_at == OccurredAt(50)
    assert condition.source == TimerAtSource(fire_at=50)
    scheduled = tuple(
        row.event_id
        for row in progress.continuation_conditions
        if row.next_fire_at is not None
    )
    armed = tuple(
        row.event_id
        for row in progress.continuation_conditions
        if row.next_fire_at is None
    )
    assert scheduled == (SubscriptionId("watch"),)
    assert set(armed) == {SubscriptionId("webhook"), SubscriptionId("files")}
    assert conditions[SubscriptionId("webhook")].source == WebhookEventSource(
        endpoint_id="incoming"
    )
    assert conditions[SubscriptionId("files")].source == FileEventSource(
        paths=("watched",)
    )


@pytest.mark.anyio
async def test_attention_keeps_canonical_request_attribution_when_a_sibling_is_unavailable():
    class AttentionPort(ReadPort):
        async def directory(self, call):
            directory = await super().directory(call)
            original = directory.entries[0]
            return directory.model_copy(
                update={
                    "entries": (
                        original,
                        original.model_copy(
                            update={
                                "intent": original.intent.model_copy(
                                    update={
                                        "context_id": ContextId("quarantined"),
                                        "operation_id": OperationId(
                                            "create-quarantined"
                                        ),
                                    }
                                )
                            }
                        ),
                    )
                }
            )

        def held(self, context_id):
            if context_id == ContextId("quarantined"):
                raise ContextRuntimeUnavailableError(context_id)
            return super().held(context_id)

        async def pending_requests(self, call, context_id):
            return (
                _card(
                    "canonical-request",
                    context_id,
                    run_id="actual-owner-run",
                    request=_confirmation(
                        "Investigate outage", "Review the canonical result"
                    ),
                    at=4,
                    channel="selected-channel",
                ),
            )

    port = AttentionPort()
    service = ContextUseCases(
        dashboard_queries(
            port,
            clock=lambda: OccurredAt(10),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    view = (await service.read(call(), service.queries.attention)).unwrap()
    assert [source.context_id for source in view.sources] == [
        port.owner,
        ContextId("quarantined"),
    ]
    assert view.sources[0].pending_request_count == 1
    assert view.sources[1].availability.value == "unavailable"
    assert view.sources[1].title is None
    (request,) = view.pending_requests
    assert (request.context_id, request.channel_id, request.message_id) == (
        port.owner,
        ChannelId("selected-channel"),
        MessageId("canonical-request"),
    )
    assert request.title == "Investigate outage"
    assert request.description == "Review the canonical result"
    unauthenticated = call().model_copy(update={"principal_id": None})
    assert (
        await service.read(unauthenticated, service.queries.attention)
    ).failure().kind.value == "unauthenticated"


@pytest.mark.anyio
async def test_unknown_context_is_a_not_found_application_result():
    class MissingPort(ReadPort):
        async def read(self, call, context_id, question):
            raise ContextNotFoundError(context_id)

    port = MissingPort()
    service = ContextUseCases(
        dashboard_queries(
            port,
            clock=lambda: OccurredAt(10),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    result = await service.read(call(), service.queries.detail, ContextId("missing"))
    assert result.failure().kind.value == "not_found"


@pytest.mark.anyio
async def test_unopened_context_directory_entry_never_fabricates_current_metadata():
    class UnopenedPort(ReadPort):
        async def directory(self, call):
            current = await super().directory(call)
            return current.model_copy(
                update={
                    "entries": (
                        current.entries[0].model_copy(
                            update={
                                "phase": ContextProvisioningPhase.INTENT,
                                "opened_message_id": None,
                            }
                        ),
                    )
                }
            )

        def held(self, context_id):
            raise ContextRuntimeUnavailableError(context_id)

    port = UnopenedPort()
    queries = dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    directory = await queries.directory(call())
    (row,) = directory.items
    assert row.context_id == port.owner
    assert row.availability.value == "unavailable"
    assert row.title is None
    assert row.instructions is None
    assert row.revision is None


@pytest.mark.anyio
async def test_workspace_results_name_a_child_still_being_created():
    """A Host killed while an Agent created a child leaves that child an intent."""

    workspace, child = ContextId("workspace"), ContextId("child")

    class Family(ReadPort):
        async def directory(self, call):
            personal = (await super().directory(call)).entries[0]

            def below(owner, parent, layer, **phase):
                return personal.model_copy(
                    update={
                        "intent": personal.intent.model_copy(
                            update={
                                "context_id": owner,
                                "parent_context_id": parent,
                                "layer": layer,
                                "operation_id": OperationId(f"create-{owner}"),
                                "title": f"The {owner}",
                            }
                        ),
                        "provisioning_message_id": MessageId(f"provision-{owner}"),
                        **phase,
                    }
                )

            return ContextDirectory(
                personal_context_id=self.owner,
                entries=(
                    personal,
                    below(workspace, self.owner, AgentRole.WORKSPACE),
                    below(
                        child,
                        workspace,
                        AgentRole.CHILD,
                        phase=ContextProvisioningPhase.INTENT,
                        opened_message_id=None,
                    ),
                ),
            )

        def rows(self, tx):
            tx.put(
                _delivering("report", ("workspace-result", 3)).model_copy(
                    update={"context_id": workspace}
                ),
                _result_body(),
            )

        def fact(self, message_id):
            return _completion("report", "workspace-result", message_id, 3)

        def held(self, context_id):
            if context_id == child:
                raise ContextRuntimeUnavailableError(context_id)
            return super().held(context_id)

    port = Family()
    queries = dashboard_queries(port, clock=lambda: OccurredAt(10))

    for asked in (workspace, child):
        view = await queries.workspace_results(call(), asked)
        assert [item.result_id for item in view.items] == ["workspace-result"]
        assert [source.context_id for source in view.sources] == [workspace]
        (named,) = view.unavailable
        assert (named.context_id, named.unavailable_context_id) == (child, child)
        assert (named.title, named.cause, named.failure) == (
            "The child",
            ContextUnavailableCause.BEING_CREATED,
            None,
        )


async def test_attention_describes_an_approval_with_the_reasons_it_gives():
    class AttentionPort(ReadPort):
        async def pending_requests(self, call, context_id):
            return (
                _card(
                    "approval-request",
                    context_id,
                    run_id="actual-owner-run",
                    request=ApprovalRequest(
                        goal_epoch=0,
                        intent=InteractionIntent.APPROVAL,
                        title="2 permissions required",
                        permissions=(
                            PermissionRequest(
                                requirements=(
                                    PermissionRequirement(
                                        object=FilesystemPermissionObject(
                                            instance_id=InstanceId(
                                                "presentation-instance"
                                            ),
                                            namespace=FilesystemNamespace.HOST,
                                            owner_context_id=None,
                                            path="/srv/report.csv",
                                        ),
                                        level=PermissionLevel.READ,
                                    ),
                                ),
                                reason="Read the export",
                            ),
                            PermissionRequest(
                                requirements=(
                                    PermissionRequirement(
                                        object=FilesystemPermissionObject(
                                            instance_id=InstanceId(
                                                "presentation-instance"
                                            ),
                                            namespace=FilesystemNamespace.HOST,
                                            owner_context_id=None,
                                            path="/srv/archive",
                                        ),
                                        level=PermissionLevel.READ_WRITE,
                                    ),
                                ),
                                reason="Archive the export",
                            ),
                        ),
                    ),
                    at=4,
                    channel="selected-channel",
                ),
            )

    port = AttentionPort()
    service = ContextUseCases(
        dashboard_queries(
            port,
            clock=lambda: OccurredAt(10),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    (request,) = (
        (await service.read(call(), service.queries.attention))
        .unwrap()
        .pending_requests
    )
    assert request.description == "Read the export\nArchive the export"


@pytest.mark.anyio
async def test_attention_states_when_each_request_was_asked_oldest_first():
    second = ContextId("second-workspace")
    asked = {
        # The first workspace asks after the second; within it, earlier first.
        "personal": ((MessageId("later"), 30), (MessageId("latest"), 40)),
        second: ((MessageId("earliest"), 10),),
    }

    class AttentionPort(ReadPort):
        async def directory(self, call):
            directory = await super().directory(call)
            original = directory.entries[0]
            sibling = original.model_copy(
                update={
                    "intent": original.intent.model_copy(
                        update={
                            "context_id": second,
                            "operation_id": OperationId("create-second"),
                        }
                    )
                }
            )
            return directory.model_copy(update={"entries": (original, sibling)})

        async def pending_requests(self, call, context_id):
            return tuple(
                _card(
                    str(message_id),
                    context_id,
                    run_id="asking-run",
                    request=_confirmation(str(message_id), ""),
                    at=at,
                    channel="operator",
                )
                for message_id, at in asked[context_id]
            )

    port = AttentionPort()
    service = ContextUseCases(
        dashboard_queries(
            port,
            clock=lambda: OccurredAt(50),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(50)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )

    attention = (await service.read(call(), service.queries.attention)).unwrap()

    assert [
        (request.context_id, request.message_id, request.asked_at)
        for request in attention.pending_requests
    ] == [
        (second, MessageId("earliest"), OccurredAt(10)),
        (ContextId("personal"), MessageId("later"), OccurredAt(30)),
        (ContextId("personal"), MessageId("latest"), OccurredAt(40)),
    ]


@pytest.mark.anyio
async def test_progress_keeps_the_latest_of_each_ending_and_history_keeps_every_one() -> (
    None
):
    record = ReadPort().record(ContextId("personal"))
    configuration = resolve_context(ContextLineage(nodes=(record,)))
    reference = configuration_ref(configuration)
    count = 200
    settled = {index: float(index + 1) for index in range(count)}
    settled[20] = 10_000.0
    settled[count - 1] = settled[count - 2]
    runs = tuple(
        _inference(
            f"run-{index:03}",
            InferencePhase.FAILED if index == 10 else InferencePhase.SUCCEEDED,
            settled=settled[index],
            failure=_failure("It stopped") if index == 10 else None,
            configuration_ref=reference,
        )
        for index in range(count)
    )

    class LongHistoryPort(InferencePort):
        def rows(self, tx):
            keep_configuration(tx, configuration)
            super().rows(tx)

    port = LongHistoryPort(*runs)

    def clock() -> OccurredAt:
        return OccurredAt(20_000)

    queries = dashboard_queries(
        port, clock=clock, result_queries=ContextResultQueries(port, clock=clock)
    )
    identities = tuple(inference_public_id(run.origin) for run in runs)
    progress = await queries.progress(call(), port.owner)
    history = await queries.inferences(call(), port.owner)
    historical = await queries.inference(call(), port.owner, identities[0])

    assert progress.inferences[0].inference_id == identities[-1]
    assert {row.inference_id for row in progress.inferences} == {
        identities[-1],
        identities[10],
        identities[20],
    }
    assert tuple(row.inference_id for row in history.items) == tuple(
        reversed(identities)
    )
    assert historical.inference == history.items[-1]


@pytest.mark.anyio
async def test_run_detail_counts_every_recorded_execution(tmp_path: Path) -> None:
    context = await open_worked_context(
        tmp_path / "long.db", context_id=ContextId("personal")
    )
    inference = await context.answers(await context.hears("job"))
    for turn in range(120):
        await context.thinks_and_runs(
            f"code-{turn:03}",
            inference,
            UsageMetrics(input_tokens=1, output_tokens=1),
            turn=turn,
        )

    def clock() -> OccurredAt:
        return OccurredAt(20_000)

    port = DashboardReads(context.store)
    queries = dashboard_queries(
        port, clock=clock, result_queries=ContextResultQueries(port, clock=clock)
    )
    detail = await queries.inference(
        call(), context.store.context_id, inference_public_id(inference.origin)
    )

    assert detail.code_run_count == 120
    assert detail.turn_count == 120
    await context.close()


@pytest.mark.anyio
async def test_home_sums_closed_child_and_takes_work_timers_and_requests_from_open_only(
    tmp_path: Path,
) -> None:
    personal = await open_worked_context(
        tmp_path / "personal.db", context_id=ContextId("personal")
    )
    workspace = await open_worked_context(
        tmp_path / "workspace.db",
        context_id=ContextId("workspace"),
        parent=personal.store.context_id,
        layer=AgentRole.WORKSPACE,
    )
    child = await open_worked_context(
        tmp_path / "child.db",
        context_id=ContextId("child"),
        parent=workspace.store.context_id,
        layer=AgentRole.CHILD,
    )
    try:
        ws_inf = await workspace.answers(await workspace.hears("start"))
        await workspace.thinks_and_runs(
            "ws-code-0",
            ws_inf,
            UsageMetrics(input_tokens=40, output_tokens=10),
            turn=0,
        )
        child.time = 500.0
        child_inf = await child.answers(await child.hears("subtask"))
        await child.thinks_and_runs(
            "child-code-0",
            child_inf,
            UsageMetrics(input_tokens=120, output_tokens=30),
            turn=0,
        )
        await child.concludes(child_inf, turn=1)
        await child.closes()

        # Leave an open WorkItem, a timer, and a pending request on the closed child,
        # and an open WorkItem on the open workspace.
        ws_item = WorkItemRecord(
            context_id=workspace.store.context_id,
            work_item_id=WorkItemId("ws-item"),
            goal="Open workspace work",
            phase=WorkPhase.ACTIVE,
            created_by_run_id=inference_public_id(ws_inf.origin),
            clock=WorkClock(created_at=OccurredAt(100.0), updated_at=OccurredAt(100.0)),
        )
        child_item = WorkItemRecord(
            context_id=child.store.context_id,
            work_item_id=WorkItemId("child-item"),
            goal="Closed child work",
            phase=WorkPhase.ACTIVE,
            clock=WorkClock(created_at=OccurredAt(200.0), updated_at=OccurredAt(200.0)),
        )
        closed_timer = EventSubscriptionRecord(
            subscription=HeldSubscription(
                filesystem_source=None,
                origin=EventSubscriptionOrigin.AGENT,
                subscription_id=SubscriptionId("closed-timer"),
                owner_context_id=child.store.context_id,
                source=TimerAtSource(fire_at=900.0),
            ),
            registered_message_id=MessageId("closed-timer-registered"),
            registered_at=OccurredAt(1.0),
            due_at=OccurredAt(900.0),
        )
        await workspace.store.step(lambda tx: tx.put(ws_item))
        await child.store.step(lambda tx: tx.put(child_item, closed_timer))
        closed_card = _card(
            "closed-req",
            child.store.context_id,
            run_id="run-closed",
            request=_confirmation("Confirm", "Should not suppress open work"),
            at=510.0,
            channel="channel-closed",
        )

        class FamilyReads(DashboardReads):
            async def directory(self, call_ctx: object) -> ContextDirectory:
                del call_ctx
                specs = (
                    (personal.store.context_id, None, AgentRole.PERSONAL),
                    (
                        workspace.store.context_id,
                        personal.store.context_id,
                        AgentRole.WORKSPACE,
                    ),
                    (
                        child.store.context_id,
                        workspace.store.context_id,
                        AgentRole.CHILD,
                    ),
                )
                return ContextDirectory(
                    personal_context_id=personal.store.context_id,
                    entries=tuple(
                        ContextDirectoryEntry(
                            intent=ContextProvisioningIntent(
                                context_id=owner,
                                parent_context_id=parent_id,
                                layer=layer,
                                operation_id=OperationId(str(owner)),
                                instructions="Recorded work",
                                initial_responsible=responsible_descriptor(owner),
                                initial_declarations=ContextDeclarations(),
                                parent_endpoint=None
                                if parent_id is None
                                else responsible_descriptor(parent_id),
                            ),
                            phase=ContextProvisioningPhase.READY,
                            provisioning_message_id=MessageId(f"provision-{owner}"),
                            opened_message_id=MessageId(f"open-{owner}"),
                        )
                        for owner, parent_id, layer in specs
                    ),
                )

            async def pending_requests(
                self, call_ctx: object, context_id: ContextId
            ) -> tuple[PostedCommunicationMessage, ...]:
                del call_ctx
                if context_id == child.store.context_id:
                    return (closed_card,)
                return ()

        port = FamilyReads(personal.store, workspace.store, child.store)

        def clock() -> OccurredAt:
            return OccurredAt(1_000.0)

        queries = dashboard_queries(
            port, clock=clock, result_queries=ContextResultQueries(port, clock=clock)
        )
        directory = await queries.workspaces(call(), include_home=True)

        (home,) = directory.home
        assert home.context_id == workspace.store.context_id
        # Totals and updated_at include the closed child (child concludes adds 3 in / 1 out).
        assert home.totals.input_tokens == 163
        assert home.totals.output_tokens == 41
        assert home.updated_at is not None and home.updated_at >= OccurredAt(500.0)
        # Timers, pending requests and work in progress come from open Contexts only.
        assert home.triggers == ()
        assert home.working is True
        assert home.work is not None
        assert home.work.context_id == workspace.store.context_id
        assert home.work.work_item_id == WorkItemId("ws-item")

        # Once the open workspace settles, a closed child's work does not mark
        # the workspace as working.
        await workspace.concludes(ws_inf, turn=1)
        await workspace.store.step(
            lambda tx: tx.put(ws_item.model_copy(update={"phase": WorkPhase.COMPLETED}))
        )
        idle = (await queries.workspaces(call(), include_home=True)).home[0]
        assert idle.working is False
        assert idle.work is None
        assert idle.triggers == ()
        assert idle.totals.input_tokens == 166
        assert idle.totals.output_tokens == 42
    finally:
        for store in (personal, workspace, child):
            await store.close()


async def test_home_caches_closed_child_until_reopened_or_deleted_and_skips_unrelated_periods(
    tmp_path: Path,
) -> None:
    personal = await open_worked_context(
        tmp_path / "personal.db",
        context_id=ContextId("ctx-personal"),
        layer=AgentRole.PERSONAL,
    )
    workspace = await open_worked_context(
        tmp_path / "workspace.db",
        context_id=ContextId("ctx-workspace"),
        parent=personal.store.context_id,
        layer=AgentRole.WORKSPACE,
    )
    child = await open_worked_context(
        tmp_path / "child.db",
        context_id=ContextId("ctx-child"),
        parent=workspace.store.context_id,
        layer=AgentRole.CHILD,
    )
    try:
        workspace.time = 100.0
        ws_inf = await workspace.answers(await workspace.hears("Workspace work"))
        await workspace.thinks_and_runs(
            "ws-run", ws_inf, UsageMetrics(input_tokens=100, output_tokens=20)
        )
        await workspace.concludes(ws_inf, turn=1)

        child.time = 200.0
        child_inf = await child.answers(await child.hears("Child work"))
        await child.thinks_and_runs(
            "child-run", child_inf, UsageMetrics(input_tokens=60, output_tokens=15)
        )
        await child.concludes(child_inf, turn=1)
        await child.closes()

        hub = LogAdvanceHub(location="test.closed_child_cache")
        present = [
            (personal.store.context_id, None, AgentRole.PERSONAL),
            (
                workspace.store.context_id,
                personal.store.context_id,
                AgentRole.WORKSPACE,
            ),
            (child.store.context_id, workspace.store.context_id, AgentRole.CHILD),
        ]

        unread: set[ContextId] = set()

        class MutableFamilyReads(DashboardReads):
            async def read(self, call, context_id, question):
                if context_id in unread:
                    raise ContextRuntimeUnavailableError(context_id)
                return await super().read(call, context_id, question)

            async def directory(self, call_ctx: object) -> ContextDirectory:
                del call_ctx
                return ContextDirectory(
                    personal_context_id=personal.store.context_id,
                    entries=tuple(
                        ContextDirectoryEntry(
                            intent=ContextProvisioningIntent(
                                context_id=owner,
                                parent_context_id=parent_id,
                                layer=layer,
                                operation_id=OperationId(str(owner)),
                                instructions="Recorded work",
                                initial_responsible=responsible_descriptor(owner),
                                initial_declarations=ContextDeclarations(),
                                parent_endpoint=None
                                if parent_id is None
                                else responsible_descriptor(parent_id),
                            ),
                            phase=ContextProvisioningPhase.READY,
                            provisioning_message_id=MessageId(f"provision-{owner}"),
                            opened_message_id=MessageId(f"open-{owner}"),
                        )
                        for owner, parent_id, layer in present
                    ),
                )

        port = MutableFamilyReads(personal.store, workspace.store, child.store)

        def clock() -> OccurredAt:
            return OccurredAt(10_000.0)

        queries = dashboard_queries(
            port,
            clock=clock,
            result_queries=ContextResultQueries(port, clock=clock),
            subscribe_changes=hub.subscribe_changes,
        )

        # Cold Home read opens the closed child once and caches its totals.
        cold = (await queries.workspaces(call(), include_home=True)).home[0]
        assert cold.totals.input_tokens == 166
        assert port.asked.count(child.store.context_id) == 1

        # Repeated Home read does not open the closed child's store again.
        port.asked.clear()
        repeated = (await queries.workspaces(call(), include_home=True)).home[0]
        assert repeated.totals == cold.totals
        assert repeated.updated_at == cold.updated_at
        assert child.store.context_id not in port.asked

        # A period window after the child's activity skips opening the child store.
        port.asked.clear()
        later = await queries.receipts_period(call(), since=5_000.0, until=10_000.0)
        assert later.input_tokens == 0
        assert child.store.context_id not in port.asked

        # A period window covering the child counts it from cache without opening it.
        port.asked.clear()
        covered = await queries.receipts_period(call(), since=0.0, until=10_000.0)
        assert covered.input_tokens == 166
        assert child.store.context_id not in port.asked

        # Reopening the child publishes a log advance, invalidating its cache entry.
        personal_rec = await personal.store.read(context_record)
        ws_rec = await workspace.store.read(context_record)
        await child.reopens(personal_rec, ws_rec)
        child.time = 6_000.0
        reopened_inf = await child.answers(await child.hears("More child work"))
        await child.thinks_and_runs(
            "child-run-2", reopened_inf, UsageMetrics(input_tokens=40, output_tokens=10)
        )
        await child.concludes(reopened_inf, turn=1)
        pos = await child.store.read(lambda rows: rows.position)
        hub.publish_for_context(child.store.context_id, pos).unwrap()

        port.asked.clear()
        after_reopen = (await queries.workspaces(call(), include_home=True)).home[0]
        assert child.store.context_id in port.asked
        assert after_reopen.totals.input_tokens == 209

        # Closing it again re-populates the cache; deleting it drops it immediately.
        await child.closes()
        pos = await child.store.read(lambda rows: rows.position)
        hub.publish_for_context(child.store.context_id, pos).unwrap()

        # While the child cannot be read, the total says that it is not the whole.
        unread.add(child.store.context_id)
        without = (await queries.workspaces(call(), include_home=True)).home[0]
        assert (without.totals.input_tokens, without.totals.incomplete) == (103, True)
        unread.clear()
        assert not after_reopen.totals.incomplete
        await queries.workspaces(call(), include_home=True)
        port.asked.clear()
        await queries.workspaces(call(), include_home=True)
        assert child.store.context_id not in port.asked

        present.pop()
        after_delete = (await queries.workspaces(call(), include_home=True)).home[0]
        assert after_delete.totals.input_tokens == 103
    finally:
        for store in (personal, workspace, child):
            await store.close()


async def test_closed_child_home_cache_evicts_least_recently_used_at_its_bound(
    tmp_path: Path,
) -> None:
    personal = await open_worked_context(
        tmp_path / "personal.db",
        context_id=ContextId("ctx-personal"),
        layer=AgentRole.PERSONAL,
    )
    workspace = await open_worked_context(
        tmp_path / "workspace.db",
        context_id=ContextId("ctx-workspace"),
        parent=personal.store.context_id,
        layer=AgentRole.WORKSPACE,
    )
    children = [
        await open_worked_context(
            tmp_path / f"child-{idx}.db",
            context_id=ContextId(f"ctx-child-{idx}"),
            parent=workspace.store.context_id,
            layer=AgentRole.CHILD,
        )
        for idx in range(3)
    ]
    try:
        for idx, child in enumerate(children):
            child.time = 200.0 + idx * 10.0
            inf = await child.answers(await child.hears(f"Child {idx}"))
            await child.thinks_and_runs(
                f"child-run-{idx}", inf, UsageMetrics(input_tokens=10, output_tokens=5)
            )
            await child.concludes(inf, turn=1)
            await child.closes()

        child_specs = [
            (child.store.context_id, workspace.store.context_id, AgentRole.CHILD)
            for child in children
        ]

        class BoundedReads(DashboardReads):
            async def directory(self, call_ctx: object) -> ContextDirectory:
                del call_ctx
                specs = (
                    (personal.store.context_id, None, AgentRole.PERSONAL),
                    (
                        workspace.store.context_id,
                        personal.store.context_id,
                        AgentRole.WORKSPACE,
                    ),
                    *child_specs,
                )
                return ContextDirectory(
                    personal_context_id=personal.store.context_id,
                    entries=tuple(
                        ContextDirectoryEntry(
                            intent=ContextProvisioningIntent(
                                context_id=owner,
                                parent_context_id=parent_id,
                                layer=layer,
                                operation_id=OperationId(str(owner)),
                                instructions="Recorded work",
                                initial_responsible=responsible_descriptor(owner),
                                initial_declarations=ContextDeclarations(),
                                parent_endpoint=None
                                if parent_id is None
                                else responsible_descriptor(parent_id),
                            ),
                            phase=ContextProvisioningPhase.READY,
                            provisioning_message_id=MessageId(f"provision-{owner}"),
                            opened_message_id=MessageId(f"open-{owner}"),
                        )
                        for owner, parent_id, layer in specs
                    ),
                )

        port = BoundedReads(
            personal.store, workspace.store, *(child.store for child in children)
        )
        queries = dashboard_queries(
            port,
            clock=lambda: OccurredAt(1_000.0),
            result_queries=ContextResultQueries(
                port, clock=lambda: OccurredAt(1_000.0)
            ),
            closed_child_cache_limit=2,
        )

        first = (await queries.workspaces(call(), include_home=True)).home[0]
        assert first.totals.input_tokens == 39

        # Limit=2 kept children 1 and 2 and evicted child 0; reading [2, 1, 0]
        # hits cache for 2 and 1 and only re-reads the evicted child 0.
        child_specs.reverse()
        port.asked.clear()
        second = (await queries.workspaces(call(), include_home=True)).home[0]
        assert second.totals.input_tokens == 39
        assert children[0].store.context_id in port.asked
        assert children[1].store.context_id not in port.asked
        assert children[2].store.context_id not in port.asked
    finally:
        for store in (personal, workspace, *children):
            await store.close()


async def test_concurrent_drain_does_not_let_an_in_flight_read_cache_a_reopened_child(
    tmp_path: Path,
) -> None:
    personal = await open_worked_context(
        tmp_path / "personal.db",
        context_id=ContextId("ctx-personal"),
        layer=AgentRole.PERSONAL,
    )
    workspace = await open_worked_context(
        tmp_path / "workspace.db",
        context_id=ContextId("ctx-workspace"),
        parent=personal.store.context_id,
        layer=AgentRole.WORKSPACE,
    )
    child = await open_worked_context(
        tmp_path / "child.db",
        context_id=ContextId("ctx-child"),
        parent=workspace.store.context_id,
        layer=AgentRole.CHILD,
    )
    try:
        workspace.time = 100.0
        ws_inf = await workspace.answers(await workspace.hears("Workspace work"))
        await workspace.thinks_and_runs(
            "ws-run", ws_inf, UsageMetrics(input_tokens=100, output_tokens=20)
        )
        await workspace.concludes(ws_inf, turn=1)

        child.time = 200.0
        child_inf = await child.answers(await child.hears("Child work"))
        await child.thinks_and_runs(
            "child-run", child_inf, UsageMetrics(input_tokens=60, output_tokens=15)
        )
        await child.concludes(child_inf, turn=1)
        await child.closes()

        hub = LogAdvanceHub(location="test.concurrent_reopen")
        read_started = anyio.Event()
        release_read = anyio.Event()
        hold_once = True

        class BarrierFamilyReads(DashboardReads):
            async def directory(self, call_ctx: object) -> ContextDirectory:
                del call_ctx
                specs = (
                    (personal.store.context_id, None, AgentRole.PERSONAL),
                    (
                        workspace.store.context_id,
                        personal.store.context_id,
                        AgentRole.WORKSPACE,
                    ),
                    (
                        child.store.context_id,
                        workspace.store.context_id,
                        AgentRole.CHILD,
                    ),
                )
                return ContextDirectory(
                    personal_context_id=personal.store.context_id,
                    entries=tuple(
                        ContextDirectoryEntry(
                            intent=ContextProvisioningIntent(
                                context_id=owner,
                                parent_context_id=parent_id,
                                layer=layer,
                                operation_id=OperationId(str(owner)),
                                instructions="Recorded work",
                                initial_responsible=responsible_descriptor(owner),
                                initial_declarations=ContextDeclarations(),
                                parent_endpoint=None
                                if parent_id is None
                                else responsible_descriptor(parent_id),
                            ),
                            phase=ContextProvisioningPhase.READY,
                            provisioning_message_id=MessageId(f"provision-{owner}"),
                            opened_message_id=MessageId(f"open-{owner}"),
                        )
                        for owner, parent_id, layer in specs
                    ),
                )

            async def read[AnswerT](
                self,
                call_ctx: object,
                context_id: ContextId,
                question: Callable[[object], AnswerT],
            ) -> AnswerT:
                nonlocal hold_once
                answer = await super().read(call_ctx, context_id, question)
                if context_id == child.store.context_id and hold_once:
                    hold_once = False
                    read_started.set()
                    await release_read.wait()
                return answer

        port = BarrierFamilyReads(personal.store, workspace.store, child.store)
        queries = dashboard_queries(
            port,
            clock=lambda: OccurredAt(10_000.0),
            result_queries=ContextResultQueries(
                port, clock=lambda: OccurredAt(10_000.0)
            ),
            subscribe_changes=hub.subscribe_changes,
        )

        async def request_a() -> None:
            await queries.workspaces(call(), include_home=True)

        async with anyio.create_task_group() as group:
            group.start_soon(request_a)
            await read_started.wait()
            personal_rec = await personal.store.read(context_record)
            ws_rec = await workspace.store.read(context_record)
            await child.reopens(personal_rec, ws_rec)
            child.time = 6_000.0
            reopened_inf = await child.answers(await child.hears("After reopen"))
            await child.thinks_and_runs(
                "child-run-2",
                reopened_inf,
                UsageMetrics(input_tokens=40, output_tokens=10),
            )
            await child.concludes(reopened_inf, turn=1)
            pos = await child.store.read(lambda rows: rows.position)
            hub.publish_for_context(child.store.context_id, pos).unwrap()
            # Request B drains the shared subscription before Request A resumes.
            await queries.workspaces(call(), include_home=False)
            release_read.set()

        port.asked.clear()
        after = (await queries.workspaces(call(), include_home=True)).home[0]
        assert child.store.context_id in port.asked
        assert after.totals.input_tokens == 209
    finally:
        for store in (personal, workspace, child):
            await store.close()


async def test_unscoped_change_clears_cached_closed_children_and_discards_in_flight_reads(
    tmp_path: Path,
) -> None:
    personal = await open_worked_context(
        tmp_path / "personal.db",
        context_id=ContextId("ctx-personal"),
        layer=AgentRole.PERSONAL,
    )
    workspace = await open_worked_context(
        tmp_path / "workspace.db",
        context_id=ContextId("ctx-workspace"),
        parent=personal.store.context_id,
        layer=AgentRole.WORKSPACE,
    )
    child = await open_worked_context(
        tmp_path / "child.db",
        context_id=ContextId("ctx-child"),
        parent=workspace.store.context_id,
        layer=AgentRole.CHILD,
    )
    try:
        child.time = 200.0
        child_inf = await child.answers(await child.hears("Child work"))
        await child.thinks_and_runs(
            "child-run", child_inf, UsageMetrics(input_tokens=60, output_tokens=15)
        )
        await child.concludes(child_inf, turn=1)
        await child.closes()

        hub = LogAdvanceHub(location="test.unscoped_invalidation")
        read_started = anyio.Event()
        release_read = anyio.Event()
        hold_next = False

        class UnscopedReads(DashboardReads):
            async def directory(self, call_ctx: object) -> ContextDirectory:
                del call_ctx
                specs = (
                    (personal.store.context_id, None, AgentRole.PERSONAL),
                    (
                        workspace.store.context_id,
                        personal.store.context_id,
                        AgentRole.WORKSPACE,
                    ),
                    (
                        child.store.context_id,
                        workspace.store.context_id,
                        AgentRole.CHILD,
                    ),
                )
                return ContextDirectory(
                    personal_context_id=personal.store.context_id,
                    entries=tuple(
                        ContextDirectoryEntry(
                            intent=ContextProvisioningIntent(
                                context_id=owner,
                                parent_context_id=parent_id,
                                layer=layer,
                                operation_id=OperationId(str(owner)),
                                instructions="Recorded work",
                                initial_responsible=responsible_descriptor(owner),
                                initial_declarations=ContextDeclarations(),
                                parent_endpoint=None
                                if parent_id is None
                                else responsible_descriptor(parent_id),
                            ),
                            phase=ContextProvisioningPhase.READY,
                            provisioning_message_id=MessageId(f"provision-{owner}"),
                            opened_message_id=MessageId(f"open-{owner}"),
                        )
                        for owner, parent_id, layer in specs
                    ),
                )

            async def read[AnswerT](
                self,
                call_ctx: object,
                context_id: ContextId,
                question: Callable[[object], AnswerT],
            ) -> AnswerT:
                nonlocal hold_next
                answer = await super().read(call_ctx, context_id, question)
                if context_id == child.store.context_id and hold_next:
                    hold_next = False
                    read_started.set()
                    await release_read.wait()
                return answer

        port = UnscopedReads(personal.store, workspace.store, child.store)
        queries = dashboard_queries(
            port,
            clock=lambda: OccurredAt(10_000.0),
            result_queries=ContextResultQueries(
                port, clock=lambda: OccurredAt(10_000.0)
            ),
            subscribe_changes=hub.subscribe_changes,
        )

        # Warm the cache and confirm a repeated read hits it.
        await queries.workspaces(call(), include_home=True)
        port.asked.clear()
        await queries.workspaces(call(), include_home=True)
        assert child.store.context_id not in port.asked

        # An unscoped change clears the whole cache.
        hub.publish(LogPosition(99)).unwrap()
        port.asked.clear()
        await queries.workspaces(call(), include_home=True)
        assert child.store.context_id in port.asked

        # An unscoped change while Request A is in flight, drained by Request B,
        # must prevent Request A from caching its in-flight read.
        hub.publish(LogPosition(100)).unwrap()
        hold_next = True
        port.asked.clear()

        async def request_a() -> None:
            await queries.workspaces(call(), include_home=True)

        async with anyio.create_task_group() as group:
            group.start_soon(request_a)
            await read_started.wait()
            hub.publish(LogPosition(101)).unwrap()
            await queries.workspaces(call(), include_home=False)
            release_read.set()

        port.asked.clear()
        await queries.workspaces(call(), include_home=True)
        assert child.store.context_id in port.asked
    finally:
        for store in (personal, workspace, child):
            await store.close()
