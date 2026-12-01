"""Native navigation reads retain exact ownership and unavailable sources."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.context_execution import bind_responsible, responsible_descriptor
from helpers.file_watch_authority import prepared_host_watch_source
from helpers.long_context_history import long_context, personal_run_naming_history
from helpers.namespace_snapshots import namespace_observation, namespace_snapshot
from helpers.python_values import python_value_ref
from helpers.step_prompts import recorded_step_prompt
from helpers.work_result_facts import recorded_result
from helpers.workspace_folders import workspace_folder_policy
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscription,
    EventSubscriptionOrigin,
    FileEventSource,
    FireOrdinal,
    MsgActionSpec,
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
from perdura.abi.plugin.provider_usage import ProviderErrorCode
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
from perdura.app.context_dashboard_queries import (
    ContextDashboardQueries,
    run_failure_cause,
)
from perdura.app.context_provisioning import ContextProvisioningService
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.context_settings_use_cases import ContextSettingsRuntime
from perdura.app.context_use_cases import ContextUseCases
from perdura.contracts.dashboard.contexts import (
    DashboardContextApplicationView,
    DashboardContextRequestView,
    DashboardContextResultView,
)
from perdura.contracts.dashboard.runs import DashboardRunFailureCause
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.events.models import EventState, EventSubscriptionRecord
from perdura.kernel.context.goal import ContextGoalReturned
from perdura.kernel.context.messages import ContextOpened
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkState,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    ModelRequestFailure,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.dashboard_seen import (
    DashboardSeenRecord,
    DashboardSeenRecorded,
    InstanceDashboardSeenState,
    reduce_dashboard_seen,
)
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.dashboard_seen import DashboardSeenKind
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DashboardDescriptorId,
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    PluginVersion,
    PrincipalId,
    RequestId,
    ResourceId,
    RunId,
    RuntimeComponentId,
    ScheduleId,
    StepId,
    StepSeq,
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


class ReadPort:
    def __init__(self, title: str | None = "Current title"):
        self.title = title
        self.owner = ContextId("personal")
        self.unavailable = False
        self.denied = False
        self.foreign = False
        self.position = LogPosition(1)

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
                        goal="Original goal",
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

    async def current(self, call, context_id):
        return (await self.snapshot(call, context_id)).current_view()

    async def snapshot(self, call, context_id):
        if self.unavailable:
            raise ContextRuntimeUnavailableError(context_id)
        owner = ContextId("foreign") if self.foreign else context_id
        return ContextState(
            log_position=self.position,
            record=ContextRecord(
                context_id=owner,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title=self.title,
                goal="Current goal",
            ),
        )

    async def applications(self, call, state, run_id=None):
        return ()

    async def pending_requests(self, call, state):
        return ()

    async def workspace_folder(self, call, context_id):
        return None

    async def stored_title(self, call, context_id):
        return None

    async def command_receipt(self, call, context_id, command_id):
        return None

    async def message(self, call, context_id, message_id):
        raise LookupError(message_id)

    async def resource(self, call, context_id, resource_id):
        raise LookupError(resource_id)


@pytest.mark.anyio
async def test_creation_time_comes_from_the_exact_opened_fact():
    class OpenedReads(ReadPort):
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            return state.model_copy(
                update={
                    "record": state.record.model_copy(
                        update={"opened_message_id": MessageId("actual-open")}
                    )
                }
            )

        async def message(self, call, context_id, message_id):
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
                    context_id=context_id,
                    provisioning_message_id=MessageId("provisioned"),
                    responsible_endpoint_id=context_endpoint_id(context_id),
                ),
            )

    port = OpenedReads()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    detail = await queries.detail(call(), port.owner)
    directory = await queries.directory(call())
    assert detail.created_at == OccurredAt(4)
    assert directory.items[0].created_at == detail.created_at
    assert directory.items[0].latest_step_activity_at is None
    assert detail.created_from_step is None


@pytest.mark.anyio
async def test_directory_projects_latest_step_activity_from_canonical_facts():
    class StepReads(ReadPort):
        def __init__(self):
            super().__init__()
            self.include_active = True

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            settled = StepProjection(
                context_id=context_id,
                run_id=RunId("settled-run"),
                step_id=StepId("settled-step"),
                seq=StepSeq(0),
                attempt=1,
                started_message_id=MessageId("settled-start"),
                started_at=OccurredAt(2),
                inbox_message_ids=(),
                terminal=StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
                terminal_message_id=MessageId("settled-terminal"),
                terminal_at=OccurredAt(3),
            )
            active = StepProjection(
                context_id=context_id,
                run_id=RunId("active-run"),
                step_id=StepId("active-step"),
                seq=StepSeq(0),
                attempt=1,
                started_message_id=MessageId("active-start"),
                started_at=OccurredAt(4),
                inbox_message_ids=(),
            )
            return state.model_copy(
                update={
                    "steps": (settled, active) if self.include_active else (settled,)
                }
            )

    port = StepReads()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    directory = await queries.directory(call())
    assert directory.items[0].latest_step_activity_at == OccurredAt(4)
    port.include_active = False
    port.position = LogPosition(2)
    settled_only = await queries.directory(call())
    assert settled_only.items[0].latest_step_activity_at == OccurredAt(3)


@pytest.mark.anyio
async def test_an_untitled_personal_context_displays_perdura():
    port = ReadPort(title=None)
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    assert (await queries.detail(call(), port.owner)).title == "Perdura"
    assert (await queries.personal(call())).title == "Perdura"


@pytest.mark.anyio
async def test_directory_uses_current_metadata_and_reports_unavailable_without_old_title():
    port = ReadPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    current = await queries.directory(call())
    assert current.items[0].title == "Current title"
    assert current.items[0].pending_request_count == 0
    assert current.items[0].failed_run_count == 0
    assert current.items[0].active_work_item_count == 0
    assert current.items[0].result_head_count == 0
    assert current.items[0].contextual_preview is None
    port.unavailable = True
    unavailable = await queries.directory(call())
    assert unavailable.items[0].availability.value == "unavailable"
    assert unavailable.items[0].title is None
    assert unavailable.items[0].pending_request_count is None
    assert unavailable.items[0].failed_run_count is None
    assert unavailable.items[0].active_work_item_count is None
    assert unavailable.items[0].result_head_count is None
    assert unavailable.items[0].contextual_preview is None
    with pytest.raises(ContextRuntimeUnavailableError):
        await queries.detail(call(), port.owner)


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

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            if context_id != self.owner:
                return state
            if failed_read == "created":
                return state.model_copy(
                    update={
                        "record": state.record.model_copy(
                            update={"opened_message_id": MessageId("opened")}
                        )
                    }
                )
            if failed_read == "result":
                payload = WorkCompleted(
                    work_item_id=WorkItemId("result-work"),
                    result=WorkResultVersion(
                        version=1,
                        goal="Publish a result",
                        done_when=None,
                        title="Publication",
                        resources=(
                            SubmittedResource(
                                resource_id=ResourceId("result-body"), name="result.md"
                            ),
                        ),
                    ),
                )
                return state.model_copy(
                    update={
                        "work": recorded_result(
                            state.work,
                            state.record.context_id,
                            payload,
                            MessageId("submitted"),
                            OccurredAt(1),
                        )
                    }
                )
            return state

        async def pending_requests(self, call, state):
            if failed_read == "pending" and state.record.context_id == self.owner:
                raise ContextRuntimeUnavailableError(self.owner)
            return ()

        async def message(self, call, context_id, message_id):
            raise ContextRuntimeUnavailableError(context_id)

    port = LateUnavailablePort()
    queries = ContextDashboardQueries(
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
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            payload = WorkCompleted(
                work_item_id=WorkItemId("result-work"),
                result=WorkResultVersion(
                    version=1,
                    goal="Publish a result",
                    done_when=None,
                    title="Publication",
                    resources=(
                        SubmittedResource(
                            resource_id=ResourceId("result-body"), name="result.md"
                        ),
                    ),
                ),
            )
            return state.model_copy(
                update={
                    "work": recorded_result(
                        state.work,
                        state.record.context_id,
                        payload,
                        MessageId("submitted"),
                        OccurredAt(1),
                    )
                }
            )

        async def message(self, call, context_id, message_id):
            raise refusal("Canonical projection refused")

    port = RefusedReadPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    with pytest.raises(refusal):
        await queries.directory(call())


@pytest.mark.anyio
async def test_directory_counts_current_work_and_heads_and_previews_latest_result():
    class PublicationPort(ReadPort):
        def __init__(self):
            super().__init__()
            self.include_requests = False
            self.result_work = WorkState()
            self.messages: dict[MessageId, Message] = {}
            for identity, at, replaces in (
                ("draft", 1, None),
                ("latest", 9, "draft"),
                ("other", 3, None),
            ):
                payload = WorkCompleted(
                    work_item_id=WorkItemId(
                        "other-work" if identity == "other" else "result-work"
                    ),
                    result=WorkResultVersion(
                        version=2
                        if (MessageId(replaces) if replaces else None) is not None
                        else 1,
                        goal="Publish a result",
                        done_when=None,
                        title=identity,
                        resources=(
                            SubmittedResource(
                                resource_id=ResourceId("result-body"), name="result.md"
                            ),
                        ),
                    ),
                )
                message_id = MessageId(identity)
                self.result_work = recorded_result(
                    self.result_work, self.owner, payload, message_id, OccurredAt(at)
                )
                self.messages[message_id] = Message(
                    meta=MessageMeta(
                        id=message_id,
                        name=parse_message_name("work.completed"),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("context"),
                        ),
                        at=OccurredAt(at),
                    ),
                    data=payload,
                )

        async def resource(self, call, context_id, resource_id):
            digest = ResourceDigest("a" * 64)
            return ResourceRecord(
                resource_id=resource_id,
                digest=digest,
                size=ByteCount(12),
                media_type=MediaType("text/markdown"),
                locator=canonical_resource_locator(digest),
            )

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            requests = (
                tuple(
                    PostedCommunicationMessage(
                        message_id=MessageId(identity),
                        channel_id=ChannelId("decision-channel"),
                        sender_endpoint_id=context_endpoint_id(context_id),
                        content=InteractionRequestContent(
                            kind=MessageContentKind.INTERACTION_REQUEST,
                            context_id=context_id,
                            run_id=RunId("request-owner"),
                            request=ConfirmationRequest(
                                intent=InteractionIntent.CONFIRMATION,
                                title=identity,
                                body="Decide the next action",
                            ),
                        ),
                        attachments=(),
                        reply_to=None,
                        occurred_at=OccurredAt(5),
                        origin=None,
                    )
                    for identity in ("z-decision", "a-decision")
                )
                if self.include_requests
                else ()
            )
            return state.model_copy(
                update={
                    "communication": CommunicationState(messages=requests),
                    "work": WorkState(
                        items=(
                            *self.result_work.items,
                            *tuple(
                                WorkItemRecord(
                                    context_id=context_id,
                                    work_item_id=WorkItemId(phase.value),
                                    goal=phase.value,
                                    phase=phase,
                                )
                                for phase in WorkPhase
                            ),
                        )
                    ),
                }
            )

        async def message(self, call, context_id, message_id):
            return self.messages[message_id]

        async def pending_requests(self, call, state):
            return state.communication.messages

    port = PublicationPort()
    queries = ContextDashboardQueries(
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
    port.include_requests = True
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
async def test_personal_is_discovered_and_foreign_or_absent_execution_is_refused():
    port = ReadPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    assert (await queries.personal(call())).context_id == port.owner
    with pytest.raises(LookupError):
        await queries.run(call(), port.owner, RunId("absent"))
    port.foreign = True
    with pytest.raises(ValueError, match="another Context"):
        await queries.detail(call(), port.owner)
    port.denied = True
    with pytest.raises(PermissionError):
        await queries.directory(call())


@pytest.mark.anyio
@pytest.mark.parametrize("observation_at_latest", [False, True])
async def test_run_reads_its_frozen_configuration_and_exact_recorded_step_refs(
    observation_at_latest: bool,
):
    class RunPort(ReadPort):
        namespace = False
        empty = False

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            current = bind_responsible(await super().snapshot(call, context_id))
            frozen = current.record.model_copy(
                update={
                    "declarations": ContextDeclarations(
                        settings=ExecutionSettings(user_timezone="UTC")
                    )
                }
            )
            run = RunRecord(
                permission_goal_epoch=0,
                driver=LlmDriverSpec(description="Fixture execution"),
                responsible_endpoint_id=current.record.responsible_endpoint_id,
                invocation=RunInvocation(
                    context_id=context_id,
                    run_id=RunId("execution"),
                    operation_id=OperationId("invoke"),
                ),
                configuration=resolve_context(ContextLineage(nodes=(frozen,))),
                admitted_message_id=MessageId("admitted"),
                admitted_at=OccurredAt(1),
                step_ids=(StepId("opaque-step"),),
                phase=RunPhase.RUNNING,
                attempt=1,
                system_recovery_ceiling=3,
            )
            changed = current.record.model_copy(
                update={
                    "revision": 1,
                    "declarations": ContextDeclarations(
                        settings=ExecutionSettings(user_timezone="Asia/Tokyo")
                    ),
                }
            )
            step = StepProjection(
                context_id=context_id,
                run_id=RunId("execution"),
                step_id=StepId("opaque-step"),
                seq=StepSeq(0),
                attempt=1,
                started_message_id=MessageId("step-started"),
                started_at=OccurredAt(2),
                inbox_message_ids=(),
            )
            state = current.model_copy(
                update={"record": changed, "runs": (run,), "steps": (step,)}
            )
            if self.empty:
                return state.model_copy(
                    update={
                        "runs": (run.model_copy(update={"step_ids": ()}),),
                        "steps": (),
                    }
                )
            if not self.namespace:
                return state
            settled = step.model_copy(
                update={
                    "terminal": StepTerminal(
                        kind=StepTerminalKind.COMPLETED,
                        output=StepOutput(value=None),
                        error=None,
                    ),
                    "terminal_message_id": MessageId("step-completed"),
                    "terminal_at": OccurredAt(3),
                }
            )
            latest = step.model_copy(
                update={
                    "step_id": StepId("latest-without-observation"),
                    "seq": StepSeq(1),
                    "started_message_id": MessageId("latest-started"),
                    "started_at": OccurredAt(4),
                }
            )
            recorded = state.model_copy(
                update={
                    "runs": (
                        run.model_copy(
                            update={"step_ids": (settled.step_id, latest.step_id)}
                        ),
                    ),
                    "steps": (settled, latest),
                }
            )
            return recorded_step_prompt(
                recorded,
                step_id=latest.step_id if observation_at_latest else settled.step_id,
                snapshot=namespace_snapshot(
                    observation=namespace_observation(total_bytes=0)
                ),
            )

    port = RunPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    detail = await queries.run(call(), port.owner, RunId("execution"))
    assert detail.configuration.settings.user_timezone == "UTC"
    assert detail.configuration.lineage[0].revision == 0
    assert detail.steps[0].context_id == port.owner
    assert detail.steps[0].run_id == RunId("execution")
    assert detail.steps[0].step_id == StepId("opaque-step")
    assert detail.observed_namespace_step is None
    port.namespace = True
    observed = await queries.run(call(), port.owner, RunId("execution"))
    assert observed.steps[-1].step_id == StepId("latest-without-observation")
    assert (
        observed.observed_namespace_step
        == observed.steps[-1 if observation_at_latest else 0]
    )
    port.empty = True
    empty = await queries.run(call(), port.owner, RunId("execution"))
    assert empty.steps == ()
    assert empty.observed_namespace_step is None


@pytest.mark.anyio
async def test_application_list_keeps_owner_and_refuses_an_unknown_run_before_loading():
    class ApplicationPort(ReadPort):
        def __init__(self):
            super().__init__()
            self.loads = 0
            self.foreign_application = False

        async def applications(self, call, state, run_id=None):
            self.loads += 1
            return (
                DashboardContextApplicationView(
                    context_id=ContextId("foreign")
                    if self.foreign_application
                    else state.record.context_id,
                    run_id=run_id,
                    id=DashboardDescriptorId("reading-desk"),
                    title="Reading desk",
                    src="/bridge/v1/contexts/grant/personal/plugins/desk/dashboard/index.html",
                    content_revision=1,
                    icon=None,
                    plugin_name=PluginName("desk"),
                    plugin_version=PluginVersion("1.0.0"),
                    bridge=None,
                    unavailable_reason=None,
                ),
            )

    port = ApplicationPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    listed = await queries.applications(call(), port.owner)
    assert listed.context_id == port.owner
    assert listed.items[0].title == "Reading desk"
    with pytest.raises(LookupError):
        await queries.applications(call(), port.owner, RunId("missing"))
    assert port.loads == 1
    port.foreign_application = True
    with pytest.raises(ValueError, match="another Context"):
        await queries.applications(call(), port.owner)


@pytest.mark.anyio
async def test_an_application_is_unseen_until_its_revision_is_viewed():
    revision = {"value": 1}

    class ApplicationPort(ReadPort):
        async def applications(self, call, state, run_id=None, *, owned_only=False):
            return (
                DashboardContextApplicationView(
                    context_id=state.record.context_id,
                    run_id=run_id,
                    id=DashboardDescriptorId("reading-desk"),
                    title="Reading desk",
                    src="/bridge/v1/contexts/grant/personal/plugins/desk/index.html",
                    content_revision=revision["value"],
                    icon=None,
                    plugin_name=PluginName("desk"),
                    plugin_version=PluginVersion("1.0.0"),
                    bridge=None,
                    unavailable_reason=None,
                ),
            )

    port = ApplicationPort()
    seen = {"state": InstanceDashboardSeenState()}
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
        dashboard_seen=lambda: seen["state"],
    )

    async def unseen() -> bool:
        return (await queries.applications(call(), port.owner)).items[0].unseen

    assert await unseen()
    seen["state"] = reduce_dashboard_seen(
        seen["state"],
        DashboardSeenRecorded(
            record=DashboardSeenRecord(
                kind=DashboardSeenKind.APPLICATION,
                context_id=port.owner,
                subject="reading-desk",
                version=1,
            )
        ),
    )
    assert not await unseen()
    revision["value"] = 2
    assert await unseen()


@pytest.mark.anyio
async def test_progress_reads_recorded_work_dependencies_without_inventing_a_plan():
    class WorkPort(ReadPort):
        populated = False

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            if not self.populated:
                return state
            return state.model_copy(
                update={
                    "work": WorkState(
                        items=(
                            WorkItemRecord(
                                context_id=context_id,
                                work_item_id=WorkItemId("read"),
                                goal="Read sources",
                                phase=WorkPhase.COMPLETED,
                            ),
                            WorkItemRecord(
                                context_id=context_id,
                                work_item_id=WorkItemId("compare"),
                                goal="Compare sources",
                                refs=(
                                    WorkRef(
                                        message_id=MessageId("source-fact"),
                                    ),
                                ),
                            ),
                        ),
                    )
                }
            )

    port = WorkPort()
    queries = ContextDashboardQueries(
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
    assert detail.activity_steps == ()
    with pytest.raises(LookupError):
        await queries.work_item(call(), port.owner, WorkItemId("missing"))


@pytest.mark.anyio
async def test_attention_reports_unavailable_source_without_treating_it_as_empty():
    port = ReadPort()
    queries = ContextDashboardQueries(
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
    assert unavailable.sources[0].failed_run_count is None
    port.denied = True
    with pytest.raises(PermissionError):
        await queries.attention(call())


def _recorded_run(state: ContextState, run_id: str, *, phase: RunPhase) -> RunRecord:
    current = bind_responsible(state)
    return RunRecord(
        permission_goal_epoch=0,
        driver=LlmDriverSpec(description="Fixture execution"),
        responsible_endpoint_id=current.record.responsible_endpoint_id,
        invocation=RunInvocation(
            context_id=state.record.context_id,
            run_id=RunId(run_id),
            operation_id=OperationId(f"invoke-{run_id}"),
        ),
        configuration=resolve_context(ContextLineage(nodes=(current.record,))),
        admitted_message_id=MessageId(f"admitted-{run_id}"),
        admitted_at=OccurredAt(1),
        phase=phase,
        settled_at=OccurredAt(2),
        attempt=1,
        system_recovery_ceiling=3,
    )


@pytest.mark.anyio
async def test_attention_keeps_only_the_latest_outstanding_failed_run():
    class FailedRunsPort(ReadPort):
        latest_phase = RunPhase.FAILED
        settled_goal = False

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = bind_responsible(await super().snapshot(call, context_id))
            runs = (
                _recorded_run(state, "earlier", phase=RunPhase.FAILED),
                _recorded_run(state, "latest", phase=self.latest_phase),
            )
            record = state.record
            if self.settled_goal:
                record = record.model_copy(
                    update={
                        "goal_outcome": ContextGoalReturned(
                            message_id=MessageId("returned"),
                            occurred_at=OccurredAt(3),
                            execution_id=RunId("latest"),
                            step_id=StepId("returned-step"),
                            value=python_value_ref("done"),
                        )
                    }
                )
            return state.model_copy(update={"record": record, "runs": runs})

    port = FailedRunsPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    outstanding = await queries.attention(call())
    assert [run.run_id for run in outstanding.failed_runs] == [RunId("latest")]
    assert outstanding.sources[0].failed_run_count == 1
    port.latest_phase = RunPhase.SUCCEEDED
    port.position = LogPosition(2)
    recovered = await queries.attention(call())
    assert recovered.failed_runs == ()
    assert recovered.sources[0].failed_run_count == 0
    port.latest_phase = RunPhase.FAILED
    port.settled_goal = True
    port.position = LogPosition(3)
    settled = await queries.attention(call())
    assert settled.failed_runs == ()
    assert settled.sources[0].failed_run_count == 0


@pytest.mark.anyio
async def test_attention_states_why_a_failed_run_stopped():
    class FailedRunPort(ReadPort):
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = bind_responsible(await super().snapshot(call, context_id))
            run = _recorded_run(state, "failed", phase=RunPhase.FAILED).model_copy(
                update={
                    "error": RunFailure(
                        category=ErrorCategory.UNKNOWN,
                        developer=DeveloperDiagnostic(
                            summary="The model provider rejected the credentials."
                        ),
                        agent_sentence="The model provider rejected the credentials.",
                        exit_code=1,
                    )
                }
            )
            return state.model_copy(update={"runs": (run,)})

    port = FailedRunPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    outstanding = await queries.attention(call())
    assert [run.failure for run in outstanding.failed_runs] == [
        "The model provider rejected the credentials."
    ]
    assert [run.failure_cause for run in outstanding.failed_runs] == [None]


@pytest.mark.parametrize(
    ("origin", "category", "model_failure", "cause"),
    [
        (
            RunFailureClaimOrigin.AGENT_CLAIMED,
            ErrorCategory.EXECUTION_FAILED,
            None,
            DashboardRunFailureCause.AGENT_REPORTED,
        ),
        (
            RunFailureClaimOrigin.SYSTEM_LIMIT,
            ErrorCategory.SANDBOX_FAILED,
            None,
            DashboardRunFailureCause.LIMIT_REACHED,
        ),
        (
            RunFailureClaimOrigin.SYSTEM_TERMINAL,
            ErrorCategory.EXECUTION_FAILED,
            ModelRequestFailure(code=ProviderErrorCode.AUTHENTICATION_FAILED),
            DashboardRunFailureCause.MODEL_REQUEST_FAILED,
        ),
        (
            RunFailureClaimOrigin.SYSTEM_TERMINAL,
            ErrorCategory.SANDBOX_FAILED,
            None,
            DashboardRunFailureCause.ENVIRONMENT_FAILED,
        ),
        (
            RunFailureClaimOrigin.SYSTEM_TERMINAL,
            ErrorCategory.RESOURCE_EXHAUSTED,
            None,
            DashboardRunFailureCause.RUNTIME_FAULT,
        ),
        (None, ErrorCategory.SANDBOX_FAILED, None, None),
    ],
)
@pytest.mark.anyio
async def test_a_failed_run_cause_follows_its_recorded_origin_and_category(
    origin: RunFailureClaimOrigin | None,
    category: ErrorCategory,
    model_failure: ModelRequestFailure | None,
    cause: DashboardRunFailureCause | None,
) -> None:
    state = await ReadPort().snapshot(call(), ContextId("owner"))
    run = _recorded_run(state, "failed", phase=RunPhase.FAILED).model_copy(
        update={
            "error": RunFailure(
                category=category,
                developer=DeveloperDiagnostic(
                    summary="Run environment unavailable; stage=lifecycle"
                ),
                exit_code=1,
                agent_sentence="The Run stopped.",
                model_failure=model_failure,
            ),
            "failure_claim_origin": origin,
        }
    )
    assert run_failure_cause(run) is cause


@pytest.mark.anyio
async def test_row_reuse_rechecks_pending_dependencies_outside_its_own_cursor():
    class DependentPort(ReadPort):
        answerable = True
        dependency_available = True

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            request = PostedCommunicationMessage(
                message_id=MessageId("external-request"),
                channel_id=ChannelId("shared-channel"),
                sender_endpoint_id=context_endpoint_id(ContextId("external-owner")),
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=ContextId("external-owner"),
                    run_id=RunId("external-run"),
                    request=ConfirmationRequest(
                        intent=InteractionIntent.CONFIRMATION,
                        title="Continue external work",
                        body="Confirm the next part",
                    ),
                ),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(4),
                origin=None,
            )
            return state.model_copy(
                update={"communication": CommunicationState(messages=(request,))}
            )

        async def pending_requests(self, call, state):
            if not self.dependency_available:
                raise ContextRuntimeUnavailableError(ContextId("external-owner"))
            return state.communication.messages if self.answerable else ()

    port = DependentPort()
    queries = ContextDashboardQueries(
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
async def test_progress_uses_actual_event_status_and_pending_schedule(tmp_path):
    proof = prepared_host_watch_source(tmp_path)

    class EventPort(ReadPort):
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            active = EventSubscriptionRecord(
                subscription=EventSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("watch"),
                    owner_context_id=context_id,
                    source=TimerAtSource(fire_at=50),
                    action=MsgActionSpec(text="Review sources"),
                ),
                registered_message_id=MessageId("watch-registered"),
            )
            exhausted = EventSubscriptionRecord(
                subscription=EventSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("spent"),
                    owner_context_id=context_id,
                    source=TimerAtSource(fire_at=20),
                    action=MsgActionSpec(text="Old review"),
                ),
                registered_message_id=MessageId("spent-registered"),
                fire_count=1,
            )
            webhook = EventSubscriptionRecord(
                subscription=EventSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("webhook"),
                    owner_context_id=context_id,
                    source=WebhookEventSource(endpoint_id="incoming"),
                    action=MsgActionSpec(text="Handle webhook"),
                ),
                registered_message_id=MessageId("webhook-registered"),
                fire_count=2,
            )
            watched = EventSubscriptionRecord(
                subscription=EventSubscription(
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("files"),
                    registered_by_run_id=RunId("file-registration"),
                    filesystem_source=proof,
                    owner_context_id=context_id,
                    source=FileEventSource(paths=("watched",)),
                    action=MsgActionSpec(text="Handle file"),
                ),
                registered_message_id=MessageId("files-registered"),
            )
            cancelled = EventSubscriptionRecord(
                subscription=EventSubscription(
                    filesystem_source=None,
                    origin=EventSubscriptionOrigin.AGENT,
                    subscription_id=SubscriptionId("cancelled"),
                    owner_context_id=context_id,
                    source=TimerAtSource(fire_at=60),
                    action=MsgActionSpec(text="Cancelled"),
                ),
                registered_message_id=MessageId("cancelled-registered"),
                cancelled=True,
            )
            return state.model_copy(
                update={
                    "events": EventState(
                        subscriptions=(active, exhausted, webhook, watched, cancelled)
                    ),
                    "schedules": ScheduleState(
                        schedules=(
                            ScheduleRecord(
                                schedule_id=ScheduleId("scheduled-review"),
                                purpose=SchedulePurpose.EVENT_TIMER,
                                due_at=OccurredAt(50),
                                target=EventTimerTarget(
                                    subscription_id=SubscriptionId("watch"),
                                    fire_ordinal=FireOrdinal(1),
                                ),
                            ),
                            ScheduleRecord(
                                schedule_id=ScheduleId("cancelled-review"),
                                purpose=SchedulePurpose.EVENT_TIMER,
                                due_at=OccurredAt(60),
                                target=EventTimerTarget(
                                    subscription_id=SubscriptionId("cancelled"),
                                    fire_ordinal=FireOrdinal(1),
                                ),
                            ),
                        )
                    ),
                }
            )

    port = EventPort()
    queries = ContextDashboardQueries(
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

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            if context_id == ContextId("quarantined"):
                raise ContextRuntimeUnavailableError(context_id)
            state = await super().snapshot(call, context_id)
            request = PostedCommunicationMessage(
                message_id=MessageId("canonical-request"),
                channel_id=ChannelId("selected-channel"),
                sender_endpoint_id=context_endpoint_id(context_id),
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=context_id,
                    run_id=RunId("actual-owner-run"),
                    request=ConfirmationRequest(
                        intent=InteractionIntent.CONFIRMATION,
                        title="Investigate outage",
                        body="Review the canonical result",
                    ),
                ),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(4),
                origin=None,
            )
            return state.model_copy(
                update={"communication": CommunicationState(messages=(request,))}
            )

        async def pending_requests(self, call, state):
            return state.communication.messages

    port = AttentionPort()
    service = ContextUseCases(
        ContextDashboardQueries(
            port,
            clock=lambda: OccurredAt(10),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    view = (await service.attention(call())).unwrap()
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
        await service.attention(unauthenticated)
    ).failure().kind.value == "unauthenticated"


@pytest.mark.anyio
async def test_unknown_context_is_a_not_found_application_result():
    class MissingPort(ReadPort):
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            if context_id != self.owner:
                raise ContextNotFoundError(context_id)
            return await super().snapshot(call, context_id)

    port = MissingPort()
    service = ContextUseCases(
        ContextDashboardQueries(
            port,
            clock=lambda: OccurredAt(10),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    result = await service.detail(call(), ContextId("missing"))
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

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            raise ContextRuntimeUnavailableError(context_id)

    port = UnopenedPort()
    queries = ContextDashboardQueries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )
    directory = await queries.directory(call())
    (row,) = directory.items
    assert row.context_id == port.owner
    assert row.availability.value == "unavailable"
    assert row.title is None
    assert row.goal is None
    assert row.revision is None


async def test_attention_describes_an_approval_with_the_reasons_it_gives():
    class AttentionPort(ReadPort):
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            request = PostedCommunicationMessage(
                message_id=MessageId("approval-request"),
                channel_id=ChannelId("selected-channel"),
                sender_endpoint_id=context_endpoint_id(context_id),
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=context_id,
                    run_id=RunId("actual-owner-run"),
                    request=ApprovalRequest(
                        goal_epoch=state.record.permission_goal_epoch,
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
                ),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(4),
                origin=None,
            )
            return state.model_copy(
                update={"communication": CommunicationState(messages=(request,))}
            )

        async def pending_requests(self, call, state):
            return state.communication.messages

    port = AttentionPort()
    service = ContextUseCases(
        ContextDashboardQueries(
            port,
            clock=lambda: OccurredAt(10),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )
    (request,) = (await service.attention(call())).unwrap().pending_requests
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

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            state = await super().snapshot(call, context_id)
            requests = tuple(
                PostedCommunicationMessage(
                    message_id=message_id,
                    channel_id=ChannelId("operator"),
                    sender_endpoint_id=context_endpoint_id(context_id),
                    content=InteractionRequestContent(
                        kind=MessageContentKind.INTERACTION_REQUEST,
                        context_id=context_id,
                        run_id=RunId("asking-run"),
                        request=ConfirmationRequest(
                            intent=InteractionIntent.CONFIRMATION,
                            title=str(message_id),
                            body="",
                        ),
                    ),
                    attachments=(),
                    reply_to=None,
                    occurred_at=OccurredAt(at),
                    origin=None,
                )
                for message_id, at in asked[context_id]
            )
            return state.model_copy(
                update={"communication": CommunicationState(messages=requests)}
            )

        async def pending_requests(self, call, state):
            return state.communication.messages

    port = AttentionPort()
    service = ContextUseCases(
        ContextDashboardQueries(
            port,
            clock=lambda: OccurredAt(50),
            result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(50)),
        ),
        runtime=MagicMock(spec=ContextSettingsRuntime),
        provisioning=MagicMock(spec=ContextProvisioningService),
        folders=workspace_folder_policy(Path("/nonexistent-perdura-instance")),
    )

    attention = (await service.attention(call())).unwrap()

    assert [
        (request.context_id, request.message_id, request.asked_at)
        for request in attention.pending_requests
    ] == [
        (second, MessageId("earliest"), OccurredAt(10)),
        (ContextId("personal"), MessageId("later"), OccurredAt(30)),
        (ContextId("personal"), MessageId("latest"), OccurredAt(40)),
    ]


@pytest.mark.anyio
async def test_progress_keeps_status_evidence_and_run_history_keeps_every_run() -> None:
    original = personal_run_naming_history(runs=200).state
    old_wait = original.runs[10].model_copy(update={"phase": RunPhase.WAITING})
    last_to_finish = original.runs[20].model_copy(
        update={"settled_at": OccurredAt(10_000)}
    )
    newest_by_clock = original.runs[30].model_copy(
        update={"admitted_at": OccurredAt(800)}
    )
    runs = list(original.runs)
    runs[10], runs[20], runs[30] = old_wait, last_to_finish, newest_by_clock
    state = original.model_copy(update={"runs": tuple(runs)})

    class LongHistoryPort(ReadPort):
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            return state

    port = LongHistoryPort()

    def clock() -> OccurredAt:
        return OccurredAt(20_000)

    queries = ContextDashboardQueries(
        port, clock=clock, result_queries=ContextResultQueries(port, clock=clock)
    )
    owner = state.record.context_id
    progress = await queries.progress(call(), owner)
    history = await queries.runs(call(), owner)
    historical = await queries.run(call(), owner, original.runs[0].invocation.run_id)

    assert progress.runs[0].run_id == runs[-1].invocation.run_id
    assert {row.run_id for row in progress.runs} == {
        run.invocation.run_id
        for run in (runs[-1], old_wait, last_to_finish, newest_by_clock)
    }
    assert progress.work_items[0].steps[0].step_id == runs[0].step_ids[0]
    assert tuple(row.run_id for row in history.items) == tuple(
        run.invocation.run_id for run in reversed(runs)
    )
    assert historical.run == history.items[-1]


@pytest.mark.anyio
async def test_run_detail_includes_the_step_count_and_the_two_displayed_references() -> (
    None
):
    state = long_context(runs=1, steps_per_run=120, messages_per_run=4).state

    class LongRunPort(ReadPort):
        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(self, call, context_id):
            return state

    def clock() -> OccurredAt:
        return OccurredAt(20_000)

    port = LongRunPort()
    queries = ContextDashboardQueries(
        port, clock=clock, result_queries=ContextResultQueries(port, clock=clock)
    )
    run = state.runs[0]
    detail = await queries.run(call(), state.record.context_id, run.invocation.run_id)

    assert detail.step_count == len(run.step_ids)
    assert detail.steps[-1].step_id == run.step_ids[-1]
    assert detail.observed_namespace_step is not None
    assert set(detail.steps) == {detail.steps[-1], detail.observed_namespace_step}
