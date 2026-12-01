from dataclasses import dataclass

import pytest
from helpers.long_context_history import LongContext, long_context
from helpers.long_context_reads import LongContextStepReads
from helpers.mock_provider import execute_python_completion
from helpers.namespace_snapshots import resident_variable
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.canonical_code import ReturnNotTakenReason
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.long_text import LongTextMarker, LongTextMarkerBody
from perdura.abi.execution.python_value import PythonValueId, PythonValueRef
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneFunction,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneHandleOperation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneVariable,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
    MediaRefBlock,
)
from perdura.abi.notice.retained_turn_window import (
    RetainedTurnWindow,
    RetainedTurnWindowMode,
)
from perdura.abi.plugin.email import EmailExecutionOwner
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion, UsageMetrics
from perdura.abi.tool.handle import BaseHandle, project_local_handle_state
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.abi.tool.handle_status import ReferenceState, ResultState, SessionState
from perdura.abi.tool.results import ToolCallRecord
from perdura.abi.tool.search_plane import SearchPlane
from perdura.abi.tool.specification import (
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleProtocolKind,
    HandleStateResult,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_search import ContextHistorySearch
from perdura.app.context_step_queries import ContextStepQueries
from perdura.contracts.dashboard.steps import (
    DashboardMailboxItemView,
    DashboardPromptCompositionView,
    DashboardRunStepView,
    DashboardStateSegmentForm,
    DashboardStepContextAvailability,
    DashboardStepContextUnavailableReason,
    DashboardStepFullContextView,
    DashboardStepResultStatus,
)
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_COMPLETED, WORK_STARTED
from perdura.kernel.context.work.models import (
    WorkCompleted,
    WorkItemId,
    WorkItemRecord,
    WorkPhase,
    WorkStarted,
    WorkState,
)
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentGenerationTurn,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.handle_registry import HANDLE_CLASS_REGISTRY
from perdura.kernel.execution.long_text import project_long_text_displays
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    ErrorCategory,
    StepError,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
    StepTextOutput,
)
from perdura.kernel.execution.namespace_generation import NamespaceManifestChecksum
from perdura.kernel.execution.namespace_observation import (
    StepNamespaceChangeCounts,
    StepNamespaceObservation,
)
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    build_value_excerpt,
    trunc_repr,
)
from perdura.kernel.execution.return_not_taken import return_not_taken_summary
from perdura.kernel.execution.step_interruption import StepFailureOrigin
from perdura.kernel.execution.step_prompt_record import (
    definition_segment_digest,
    derive_step_prompt_record,
    recorded_definition_segment,
)
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.execution.variable_memory import OVERSIZED_RESIDENT_VARIABLE_BYTES
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.syscall.messages import (
    SYSCALL_REQUESTED,
    SyscallRequested,
    SyscallSucceeded,
)
from perdura.plugins.builtin.browser.browser import BrowserSession
from perdura.plugins.builtin.email.tool import EmailHandle
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EmailConnectionId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RequestId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
    StepSeq,
)
from perdura.primitive.json import canonical_json
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from perdura.primitive.text import (
    NOT_RECOVERABLE,
    OBSERVATION_TEXT_CHAR_LIMIT,
    Keep,
    RecoveryKind,
    fold_text,
    read_omission,
)
from pydantic import BaseModel

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("context"), run_id=RunId("run")
)

CONTEXT_ID = ContextId("long-context")
RUN_ID = RunId("run-0")
_RECORDED_PROMPTS: dict[MessageId, AgentPromptSnapshot] = {}
_JOB_MEMORY_FILES_PATH = "shared/memory"
_THIRD_PARTY_KIND = "deployment_rules"


def _state() -> ContextState:
    template = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    step = template.steps[0].model_copy(
        update={
            "step_id": StepId("step-1"),
            "started_at": OccurredAt(3.0),
            "execution": None,
            "terminal": None,
            "terminal_at": None,
            "terminal_message_id": None,
            "wake_message_ids": (),
            "inbox_message_ids": (),
        }
    )
    run = template.runs[0].model_copy(update={"step_ids": (step.step_id,)})
    return template.model_copy(
        update={"steps": (step,), "runs": (run,), "operations": OperationState()}
    )


def _message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("input-1"),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:step"),
            ),
            at=OccurredAt(1),
        ),
        data=MessagePosted(
            channel_id=ChannelId("operator:long-context"),
            sender_endpoint_id=dashboard_endpoint_id(str(CONTEXT_ID)),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
            attachments=(),
            origin=None,
        ),
    )


def _reads(state: ContextState, positioned: PositionedMessage) -> LongContextStepReads:
    log = {positioned[2].meta.id: positioned[2]}
    prompt_records = []
    definitions = state.prompt_definitions
    for operation in state.operations.operations:
        if operation.request.name != "model.infer":
            continue
        snapshot = _RECORDED_PROMPTS.get(operation.request_message_id)
        if snapshot is not None and isinstance(operation.origin, StepOperationOrigin):
            prompt_records.append(
                derive_step_prompt_record(snapshot, step_id=operation.origin.step_id)
            )
            definition = recorded_definition_segment(snapshot)
            digest = definition_segment_digest(definition)
            if definition is not None and digest is not None:
                definitions = definitions.recorded_if_absent(digest, definition)
        log[operation.request_message_id] = Message(
            meta=MessageMeta(
                id=operation.request_message_id,
                name=SYSCALL_REQUESTED,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("actor:syscall"),
                ),
                at=operation.requested_at,
            ),
            data=SyscallRequested(
                host_handle_source_operation_id=None,
                operation_id=operation.operation_id,
                context_id=operation.context_id,
                run_id=operation.run_id,
                origin=operation.origin,
                request=operation.request,
                deadline_at=operation.deadline_at,
            ),
        )
    state = state.model_copy(
        update={
            "step_prompts": StepPromptState(records=tuple(prompt_records)),
            "prompt_definitions": definitions,
        }
    )
    run = state.runs[0].model_copy(
        update={"step_ids": tuple(step.step_id for step in state.steps)}
    )
    return LongContextStepReads(
        LongContext(state=state.model_copy(update={"runs": (run,)}), log=log),
        handle_classes=HANDLE_CLASS_REGISTRY,
    )


async def _first_step_view(state: ContextState) -> DashboardRunStepView:
    return (
        await ContextStepQueries(
            _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
        ).summary(_call_context(), CONTEXT_ID, RUN_ID, state.steps[0].step_id)
    ).unwrap()


def _call_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("task-history-request"),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


def _decision_id(step_id: str) -> OperationId:
    return OperationId(
        derive_operation_id(
            step_id=step_id, operation_ordinal=DECISION_OPERATION_ORDINAL
        )
    )


def _recorded_prompt_operation(
    *,
    outcome: OperationOutcome | None = None,
    snapshot: AgentPromptSnapshot,
    completion: ModelCompletion | None = None,
    operation_id: str = "decision-context",
    step_id: StepId | None = None,
) -> OperationRecord:
    resolved_step_id = StepId("step-1") if step_id is None else step_id
    _RECORDED_PROMPTS[MessageId(f"{operation_id}:requested")] = snapshot
    operation = OperationRecord(
        operation_id=_decision_id(str(resolved_step_id)),
        origin=StepOperationOrigin(step_id=resolved_step_id),
        request=SyscallRequest(
            name=SyscallName("model.infer"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "driver": {
                    "kind": "llm",
                    "model_id": "model-recorded",
                    "description": "Do the work.",
                },
                "parser_version": "python-tag-v1",
            },
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=OccurredAt(30.0),
        phase=OperationPhase.REQUEST_COMMITTED,
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
    )
    if outcome is None:
        return operation
    payload = operation.model_dump(mode="python")
    if outcome is OperationOutcome.SUCCEEDED and completion is not None:
        payload.update(
            {
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.SUCCEEDED,
                "terminal_message_id": MessageId(f"{operation_id}:succeeded"),
                "terminal_at": OccurredAt(2.0),
                "result": SyscallResult(value=completion.model_dump(mode="json")),
            }
        )
        return OperationRecord.model_validate(payload)
    payload.update(
        {
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.FAILED,
            "terminal_message_id": MessageId(f"{operation_id}:failed"),
            "terminal_at": OccurredAt(2.0),
            "error": SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code="provider_failed",
                developer=DeveloperDiagnostic(summary="provider failed"),
                agent_sentence="provider failed",
                details={},
            ),
        }
    )
    return OperationRecord.model_validate(payload)


def _agent_prompt_snapshot(
    *,
    data_plane: str = '[Run]\n{"description":"Work"}',
    user_content: str = '{"text":"hello"}',
    retained: tuple[AgentGenerationTurn, ...] = (),
    media: tuple[MediaRefBlock, ...] = (),
) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        dashboard_assembly=None,
        current_visible_messages=(),
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content='{"base_instructions":["Be exact."]}',
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Run",
                    body=data_plane,
                    placement=SectionPlacement.DEFINITION,
                ),
            )
        ),
        retained_turns=retained,
        current_mailbox_content=user_content,
        current_mailbox_media=media,
        current_mailbox_segments=(
            PromptContentSegment(text=user_content, media=media),
        ),
        current_inbox_message_ids=(MessageId("input-1"),),
        timezone_policy=TimezonePolicy(),
    )


@pytest.mark.anyio
async def test_step_full_context_returns_exact_failed_request_snapshot() -> None:
    snapshot = _agent_prompt_snapshot(
        data_plane='[Run]\n{"name":"Run"}', user_content='{"text":"current"}'
    )
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.FAILED, snapshot=snapshot
                    ),
                )
            )
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.availability is DashboardStepContextAvailability.AVAILABLE
    assert context.memory_root == _JOB_MEMORY_FILES_PATH
    assert context.operation_phase is OperationPhase.SETTLED
    assert context.operation_outcome is OperationOutcome.FAILED
    assert context.operation_id == _decision_id("step-1")
    assert context.model_id == "model-recorded"
    assert context.parser_version == "python-tag-v1"
    assert context.data_plane_sections == snapshot.data_plane_sections
    assert [
        (message.role.value, message.content) for message in context.full_context
    ] == [
        (message.role.value, message.content) for message in snapshot.provider_messages
    ]
    assert context.mailbox_items == ()
    assert context.live_functions == ()
    assert context.live_handles == ()
    assert context.handle_contracts == ()
    assert context.live_variables == ()
    detail = (
        await ContextStepQueries(source).detail(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert detail.decision_operation_id == _decision_id("step-1")


@pytest.mark.anyio
async def test_step_full_context_renders_media_bearing_messages_as_block_structure() -> (
    None
):
    block = MediaRefBlock(
        resource_id="resource:shown",
        path="/workdir/attachments/report.png",
        filename="report.png",
        media_type="image/png",
        sha256="a" * 64,
        source_path="/workdir/attachments/report.png",
    )
    snapshot = _agent_prompt_snapshot(
        data_plane='[Run]\n{"name":"Run"}',
        user_content='{"text":"current"}',
        media=(block,),
    )
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.FAILED, snapshot=snapshot
                    ),
                )
            )
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    media_message = context.full_context[-1]
    assert isinstance(media_message.content, tuple)
    assert media_message.content[0]["type"] == "text"
    text_block = media_message.content[-2]["text"]
    assert isinstance(text_block, str)
    assert '{"text":"current"}' in text_block
    assert media_message.content[-1] == block.model_dump(mode="json")


@pytest.mark.anyio
async def test_step_full_context_projects_mailbox_items_and_live_namespace() -> None:
    visible_message = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("wake-1"),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:history"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": "connect my feishu"},
        guide=("Read me.mailbox[step][0]; this item has no further action.",),
    )
    namespace = AgentDataPlaneNamespaceObservation(
        functions=(
            AgentDataPlaneFunction(
                public_path="normalize",
                signature="(value: str) -> str",
                documentation_summary="Trim and lowercase.",
                is_coroutine=False,
                created_step_id=StepId("step-1"),
                last_modified_step_id=StepId("step-1"),
            ),
        ),
        handles=(
            AgentDataPlaneHandleObservation(
                public_path="browser",
                handle_type="BrowserSession",
                lifecycle_kind=HandleLifecycleKind.RESOURCE,
                state=HandleStateResult(
                    kind="browser",
                    identity={},
                    reference=ReferenceState.PRESENT,
                    session=SessionState.OPEN,
                    summary="ready",
                ),
            ),
        ),
        variables=(
            AgentDataPlaneVariable(
                public_path="raw_path",
                value_type="str",
                bounded_value_excerpt="'cal/dark_001.fits'",
                estimated_bytes=8,
            ),
        ),
        variable_memory_total_bytes=8,
    )
    snapshot = _agent_prompt_snapshot().model_copy(
        update={
            "current_visible_messages": (visible_message,),
            "namespace_observation": namespace,
            "timezone_policy": TimezonePolicy(user_timezone="Asia/Shanghai"),
        }
    )
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED, snapshot=snapshot
                    ),
                )
            )
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.mailbox_items is not None
    assert len(context.mailbox_items) == 1
    item = context.mailbox_items[0]
    assert set(type(item).model_fields) == {"index", "message", "display_at"}
    assert item.index == 0
    assert item.message == visible_message
    assert item.display_at == "Thu 1970-01-01 08:00:01 CST"
    assert item.message.meta.message_id == "wake-1"
    with pytest.raises(ValueError, match="extra_forbidden"):
        DashboardMailboxItemView.model_validate(
            {
                "index": 0,
                "message": visible_message.model_dump(mode="json"),
                "display_at": "1970-01-01T08:00:04+08:00",
                "message_ids": ["wake-1"],
            }
        )
    assert context.live_functions == namespace.functions
    assert context.live_handles == namespace.handles
    assert context.live_variables == namespace.variables
    assert context.state_form is None
    assert context.state_full_reason is None


@pytest.mark.anyio
async def test_step_full_context_projects_the_changes_state_form() -> None:
    snapshot = _agent_prompt_snapshot().model_copy(
        update={
            "current_state": CurrentState(
                full_sections=(),
                sections=(
                    AgentDataPlaneSection(
                        kind=AgentDataPlaneSectionKind.VARIABLES,
                        title="Variables",
                        body="x: int = 2",
                        placement=SectionPlacement.STATE,
                    ),
                ),
                step_index=StepSeq(9),
                form=StateSegmentForm.CHANGES,
            ),
            "current_step_index": StepSeq(9),
        }
    )
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED, snapshot=snapshot
                    ),
                )
            )
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.state_form is DashboardStateSegmentForm.CHANGES
    assert context.state_full_reason is None


def _observed_handles(
    *observations: AgentDataPlaneHandleObservation,
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(), handles=observations, variables=(), variable_memory_total_bytes=0
    )


def _observation_of(
    handle: BaseHandle, *, public_path: str
) -> AgentDataPlaneHandleObservation:
    return AgentDataPlaneHandleObservation(
        public_path=public_path,
        handle_type=type(handle).contract.handle_type,
        lifecycle_kind=type(handle).contract.lifecycle_kind,
        state=project_local_handle_state(handle),
    )


async def _full_context_of(
    namespace: AgentDataPlaneNamespaceObservation,
) -> DashboardStepFullContextView:
    snapshot = _agent_prompt_snapshot().model_copy(
        update={"namespace_observation": namespace}
    )
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED, snapshot=snapshot
                    ),
                )
            )
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    return (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()


@pytest.mark.anyio
async def test_step_full_context_joins_each_observed_resource_to_its_declaration() -> (
    None
):
    HANDLE_CLASS_REGISTRY.register_class(BrowserSession)
    HANDLE_CLASS_REGISTRY.register_class(EmailHandle)
    browser = BrowserSession(browser_id="browser-1")
    email = EmailHandle(
        connection_id=EmailConnectionId("email-connection"),
        name="main",
        email_address="ops@example.com",
        owner_context_id="long-context",
    )
    context = await _full_context_of(
        _observed_handles(
            _observation_of(browser, public_path="page"),
            _observation_of(email, public_path="account"),
        )
    )
    assert context.handle_contracts is not None
    by_type = {contract.handle_type: contract for contract in context.handle_contracts}
    assert set(by_type) == {"BrowserSession", "EmailHandle"}
    browser_contract = by_type["BrowserSession"]
    assert browser_contract.resource_type == "browser"
    assert browser_contract.lifecycle_kind is HandleLifecycleKind.RESOURCE
    assert browser_contract.identity_fields == ("browser_id",)
    assert browser_contract.protocols == (HandleProtocolKind.SESSION,)
    assert browser_contract.tier is HandleDisclosureTier.RESIDENT
    browser_method_names = {method.name for method in browser_contract.methods}
    assert {"close", "state", "new_page"} <= browser_method_names
    email_contract = by_type["EmailHandle"]
    assert email_contract.resource_type == "email"
    assert email_contract.identity_fields == (
        "name",
        "owner_context_id",
        "connection_id",
    )
    assert email_contract.protocols == ()
    email_method_names = {method.name for method in email_contract.methods}
    assert {"send", "list_folders", "state"} <= email_method_names
    assert context.live_handles is not None
    observed = {handle.public_path: handle for handle in context.live_handles}
    assert observed["page"].state.identity == {"browser_id": "browser-1"}


@pytest.mark.anyio
async def test_step_full_context_declares_one_contract_per_observed_type() -> None:
    HANDLE_CLASS_REGISTRY.register_class(BrowserSession)
    context = await _full_context_of(
        _observed_handles(
            _observation_of(
                BrowserSession(browser_id="browser-1"), public_path="first"
            ),
            _observation_of(
                BrowserSession(browser_id="browser-2"), public_path="second"
            ),
        )
    )
    assert context.live_handles is not None
    assert len(context.live_handles) == 2
    assert context.handle_contracts is not None
    assert [contract.handle_type for contract in context.handle_contracts] == [
        "BrowserSession"
    ]


@pytest.mark.anyio
async def test_step_full_context_omits_the_declaration_it_no_longer_holds() -> None:
    HANDLE_CLASS_REGISTRY.register_class(BrowserSession)
    undeclared = AgentDataPlaneHandleObservation(
        public_path="retired",
        handle_type="RetiredPluginHandle",
        lifecycle_kind=HandleLifecycleKind.LOGICAL_VIEW,
        state=HandleStateResult(
            kind="retired",
            identity={"id": "retired-1"},
            reference=ReferenceState.PRESENT,
            summary="retired handle is present",
        ),
    )
    context = await _full_context_of(
        _observed_handles(
            _observation_of(BrowserSession(browser_id="browser-1"), public_path="page"),
            undeclared,
        )
    )
    assert context.live_handles is not None
    assert {handle.public_path for handle in context.live_handles} == {
        "page",
        "retired",
    }
    assert context.handle_contracts is not None
    assert [contract.handle_type for contract in context.handle_contracts] == [
        "BrowserSession"
    ]


def _namespace_holding(
    *variables: AgentDataPlaneVariable, total_bytes: int
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=(),
        variables=variables,
        variable_memory_total_bytes=total_bytes,
    )


@pytest.mark.anyio
async def test_step_full_context_projects_the_variable_memory_the_sandbox_reported() -> (
    None
):
    context = await _full_context_of(
        _namespace_holding(
            resident_variable("frames", estimated_bytes=3000000),
            resident_variable("index", estimated_bytes=200),
            total_bytes=3000200,
        )
    )
    assert context.variable_memory is not None
    assert context.variable_memory.total_bytes == 3000200
    assert (
        context.variable_memory.oversized_resident_bytes
        == OVERSIZED_RESIDENT_VARIABLE_BYTES
    )
    assert set(type(context.variable_memory).model_fields) == {
        "total_bytes",
        "oversized_resident_bytes",
    }


@pytest.mark.anyio
async def test_a_recorded_empty_namespace_reports_zero_variable_memory() -> None:
    context = (
        await ContextStepQueries(
            _reads(
                _state().model_copy(
                    update={
                        "operations": OperationState(
                            operations=(
                                _recorded_prompt_operation(
                                    outcome=OperationOutcome.SUCCEEDED,
                                    snapshot=_agent_prompt_snapshot(),
                                ),
                            )
                        )
                    }
                ),
                (LogPosition(1), SchemaVersion(1), _message()),
            )
        ).full_context(_call_context(), CONTEXT_ID, RUN_ID, StepId("step-1"))
    ).unwrap()
    assert context.live_variables == ()
    assert context.variable_memory is not None
    assert context.variable_memory.total_bytes == 0


@pytest.mark.anyio
async def test_native_full_context_omits_internal_window_policy_and_payload_sizes() -> (
    None
):
    snapshot = _agent_prompt_snapshot().model_copy(
        update={
            "window_policy": AgentPromptWindowPolicy(
                observation_window=10,
                code_context_keep_steps=10,
                retained_turn_window_mode=RetainedTurnWindowMode.BOUNDED,
                replay_retained_calls=False,
            ),
        }
    )
    state = _tool_call_step_state(
        ToolCallRecord(
            tool_name="info", invocation_key="call", args={}, result={}, duration_ms=0
        )
    )
    state = state.model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        snapshot=snapshot, outcome=OperationOutcome.SUCCEEDED
                    ),
                )
            )
        }
    )
    queries = ContextStepQueries(
        _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    )
    (
        await queries.full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    step = (
        await queries.summary(_call_context(), CONTEXT_ID, RUN_ID, StepId("step-1"))
    ).unwrap()
    assert len(step.tool_calls) == 1
    assert not any(
        name.endswith("_bytes") for name in step.tool_calls[0].model_dump(mode="json")
    )


@pytest.mark.anyio
async def test_step_full_context_reports_missing_decision_without_reconstruction() -> (
    None
):
    source = _reads(_state(), (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.availability is DashboardStepContextAvailability.UNAVAILABLE
    assert (
        context.unavailable_reason
        is DashboardStepContextUnavailableReason.DECISION_NOT_REQUESTED
    )
    assert context.data_plane_sections is None
    assert context.memory_root is None
    assert context.prompt_composition is None
    assert context.full_context == ()
    assert context.step_id == StepId("step-1")
    assert context.step_seq == 0


@pytest.mark.anyio
async def test_step_full_context_preserves_operation_metadata_when_snapshot_is_absent() -> (
    None
):
    legacy_operation = _recorded_prompt_operation(
        snapshot=_agent_prompt_snapshot(), operation_id="decision-without-a-prompt"
    )
    _RECORDED_PROMPTS.pop(legacy_operation.request_message_id, None)
    state = _state().model_copy(
        update={"operations": OperationState(operations=(legacy_operation,))}
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.availability is DashboardStepContextAvailability.UNAVAILABLE
    assert (
        context.unavailable_reason
        is DashboardStepContextUnavailableReason.AGENT_PROMPT_SNAPSHOT_NOT_RECORDED
    )
    assert context.operation_id == _decision_id("step-1")
    assert context.operation_phase is OperationPhase.REQUEST_COMMITTED
    assert context.operation_outcome is None
    assert context.model_id == "model-recorded"
    assert context.parser_version == "python-tag-v1"
    assert context.data_plane_sections is None
    assert context.prompt_composition is None
    assert context.full_context == ()
    assert context.step_id == StepId("step-1")
    assert context.step_seq == 0


@pytest.mark.anyio
async def test_step_detail_exposes_only_step_execution_and_terminal_facts() -> None:
    completion = execute_python_completion(
        "Reasoning followed by valid source.",
        "state['vendor'] = 'created'\nraise RuntimeError('stop')",
        usage=UsageMetrics(input_tokens=3, output_tokens=5, total_tokens=8),
    )
    execution_result = StepOutput(value=python_value_ref("step-output"))
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=StepId("step-1")
        ),
        canonical_code="state['vendor'] = 'created'\nraise RuntimeError('stop')",
        intent_summary="Reasoning followed by valid source.",
        execution_result=execution_result,
        text_output="",
    )
    terminal_error = StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="stop"),
        agent_sentence="stop",
        location="<agent>:2",
    )
    base = _state()
    step = base.steps[0].model_copy(
        update={
            "execution": execution,
            "terminal_message_id": MessageId("step-failed"),
            "terminal_at": OccurredAt(4.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=terminal_error,
                execution_result=execution_result,
                failure_origin=StepFailureOrigin.LIVE,
            ),
        }
    )
    state = base.model_copy(
        update={
            "steps": (step,),
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED,
                        snapshot=_agent_prompt_snapshot(),
                        completion=completion,
                    ),
                )
            ),
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    detail = (
        await ContextStepQueries(source).detail(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    timeline_step = (
        await ContextStepQueries(source).summary(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert detail.decision_operation_id == _decision_id("step-1")
    assert detail.status == "failed"
    assert detail.agent_summary == "Reasoning followed by valid source."
    assert timeline_step.agent_summary == detail.agent_summary
    assert (
        detail.canonical_code
        == "state['vendor'] = 'created'\nraise RuntimeError('stop')"
    )
    assert detail.terminal_error is not None
    assert detail.terminal_error.model_dump(mode="json") == {
        "category": "execution_failed",
        "summary": "stop",
        "location": "<agent>:2",
        "executed_line_count": None,
        "model_failure": None,
        "failure_code": None,
    }


@pytest.mark.anyio
async def test_step_detail_states_this_steps_own_executed_line_boundary() -> None:
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=StepId("step-1")
        ),
        canonical_code="a = 1\nb = 2\nraise RuntimeError('stop')\nc = 3",
        intent_summary="Compute two values.",
        execution_result=StepOutput(value=python_value_ref("step-output")),
        text_output="",
    )
    terminal_error = StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="stop"),
        agent_sentence="stop",
        location="agent_code:3",
    )
    base = _state()
    step = base.steps[0].model_copy(
        update={
            "execution": execution,
            "terminal_message_id": MessageId("step-failed"),
            "terminal_at": OccurredAt(4.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=terminal_error,
                execution_result=StepOutput(value=python_value_ref("step-output")),
                failure_origin=StepFailureOrigin.LIVE,
            ),
        }
    )
    state = base.model_copy(update={"steps": (step,)})
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    detail = (
        await ContextStepQueries(source).detail(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert detail.terminal_error is not None
    assert detail.terminal_error.executed_line_count == 2


@pytest.mark.anyio
@pytest.mark.parametrize("reason", tuple(ReturnNotTakenReason))
async def test_a_step_whose_return_was_not_taken_reads_as_partial(
    reason: ReturnNotTakenReason,
) -> None:
    error = StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary=return_not_taken_summary(2, reason)),
        location="agent_code:2",
        agent_sentence="Return not taken at line 2: read the output first.",
        expected=True,
        return_not_taken=True,
    )
    state = _state()
    step = state.steps[0].model_copy(
        update={
            "terminal_message_id": MessageId("step-failed"),
            "terminal_at": OccurredAt(4.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=error,
                failure_origin=StepFailureOrigin.LIVE,
            ),
        }
    )
    recorded = state.model_copy(update={"steps": (step,)})
    view = await _first_step_view(recorded)
    detail = (
        await ContextStepQueries(
            _reads(recorded, (LogPosition(1), SchemaVersion(1), _message()))
        ).detail(_call_context(), CONTEXT_ID, RUN_ID, step.step_id)
    ).unwrap()
    assert step.terminal is not None
    assert step.terminal.kind is StepTerminalKind.FAILED
    assert view.status == DashboardStepResultStatus.PARTIAL.value
    assert detail.status is DashboardStepResultStatus.PARTIAL
    assert detail.terminal_error is not None
    assert detail.terminal_error.summary == error.developer.summary


@pytest.mark.anyio
async def test_an_unexpected_failure_naming_a_return_still_reads_as_failed() -> None:
    error = StepError(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(
            summary=return_not_taken_summary(2, ReturnNotTakenReason.UNREAD_OUTPUT)
        ),
        agent_sentence=return_not_taken_summary(2, ReturnNotTakenReason.UNREAD_OUTPUT),
        location="agent_code:2",
    )
    state = _state()
    step = state.steps[0].model_copy(
        update={
            "terminal_message_id": MessageId("step-failed"),
            "terminal_at": OccurredAt(4.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=error,
                failure_origin=StepFailureOrigin.LIVE,
            ),
        }
    )
    view = await _first_step_view(state.model_copy(update={"steps": (step,)}))
    assert view.status == DashboardStepResultStatus.FAILED.value


@pytest.mark.anyio
async def test_step_detail_does_not_reparse_the_completion_for_intent() -> None:
    completion = ModelCompletion(
        content="A summary a re-parse would extract.",
        tool_calls=execute_python_completion(
            "A summary a re-parse would extract.", "result = 42"
        ).tool_calls,
        usage=UsageMetrics(input_tokens=2, output_tokens=3, total_tokens=5),
        finish_reason="stop",
    )
    base = _state()
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=StepId("step-1")
        ),
        canonical_code="result = 42",
        execution_result=StepOutput(value=python_value_ref("step-output")),
        text_output="",
    )
    step = base.steps[0].model_copy(update={"execution": execution})
    state = base.model_copy(
        update={
            "steps": (step,),
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED,
                        snapshot=_agent_prompt_snapshot(),
                        completion=completion,
                    ),
                )
            ),
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    detail = (
        await ContextStepQueries(source).detail(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert detail.agent_summary is None
    assert detail.canonical_code == "result = 42"


@pytest.mark.anyio
async def test_step_detail_projects_code_driver_body_without_model_completion() -> None:
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=StepId("step-1")
        ),
        canonical_code="channel.send('delivered')\n",
        execution_result=StepOutput(value=python_value_ref("step-output")),
        text_output="",
    )
    base = _state()
    step = base.steps[0].model_copy(update={"execution": execution})
    state = base.model_copy(update={"steps": (step,)})
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    detail = (
        await ContextStepQueries(source).detail(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert detail.agent_summary is None
    assert detail.canonical_code == "channel.send('delivered')\n"


def _timed_state(
    *,
    decision: OperationRecord | None,
    execution_ms: float,
    namespace_change_counts: StepNamespaceChangeCounts | None = None,
) -> ContextState:
    base = _state()
    execution = StepExecutionRecord(
        runtime_context=runtime_context(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=StepId("step-1")
        ),
        canonical_code="result = 1",
        execution_result=StepOutput(value=python_value_ref("step-output")),
        text_output="",
        execution_ms=execution_ms,
        namespace_change_counts=namespace_change_counts,
    )
    step = base.steps[0].model_copy(
        update={
            "execution": execution,
            "terminal_message_id": MessageId("step-completed"),
            "terminal_at": OccurredAt(4.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
            ),
        }
    )
    return base.model_copy(
        update={
            "steps": (step,),
            "operations": OperationState(
                operations=() if decision is None else (decision,)
            ),
        }
    )


def _decision_operation_between(
    requested_at: float, terminal_at: float
) -> OperationRecord:
    return OperationRecord(
        operation_id=_decision_id("step-1"),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName("model.infer"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("decision-timed:requested"),
        requested_at=OccurredAt(requested_at),
        deadline_at=OccurredAt(terminal_at + 30.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId("decision-timed:succeeded"),
        terminal_at=OccurredAt(terminal_at),
        result=SyscallResult(
            value=execute_python_completion(
                "Returning the recorded result.",
                "result = 1",
                usage=UsageMetrics(
                    input_tokens=1,
                    cached_input_tokens=0,
                    output_tokens=1,
                    total_tokens=2,
                    total_cost=0.0,
                ),
            ).model_dump(mode="json")
        ),
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
    )


@pytest.mark.anyio
async def test_step_durations_come_from_real_measurements() -> None:
    step = await _first_step_view(
        _timed_state(
            decision=_decision_operation_between(10.0, 12.5), execution_ms=1234.6
        )
    )
    assert step.inference_ms == 2500
    assert step.exec_ms == 1235


@pytest.mark.anyio
async def test_step_detail_projects_bounded_text_from_complete_execution_record() -> (
    None
):
    state = _timed_state(decision=None, execution_ms=1.0)
    step = state.steps[0]
    execution = step.execution
    assert execution is not None
    complete_text = "a" * 30000 + "middle" + "z" * 30000
    state_with_output = state.model_copy(
        update={
            "steps": (
                step.model_copy(
                    update={
                        "execution": execution.model_copy(
                            update={
                                "text_output": StepTextOutput(
                                    display=fold_text(
                                        complete_text,
                                        limit=OBSERVATION_TEXT_CHAR_LIMIT,
                                        keep=Keep.BOTH,
                                        where=NOT_RECOVERABLE,
                                    ).text,
                                    total_characters=len(complete_text),
                                    body_ref=PythonValueRef(
                                        python_value_id=PythonValueId("c" * 64)
                                    ),
                                )
                            }
                        )
                    }
                ),
            )
        }
    )
    source = _reads(state_with_output, (LogPosition(1), SchemaVersion(1), _message()))
    detail = (
        await ContextStepQueries(source).detail(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert detail.text_output is not None
    assert detail.text_output.total_characters == 60006
    assert detail.text_output.omitted_characters == 28006
    marks = [
        read_omission(line)
        for line in detail.text_output.text.splitlines()
        if read_omission(line) is not None
    ]
    assert len(marks) == 1
    assert marks[0].count == 28006
    assert marks[0].recovery is RecoveryKind.NONE


@pytest.mark.anyio
async def test_a_step_that_never_executed_has_no_measured_duration() -> None:
    state = _timed_state(decision=None, execution_ms=0.0)
    step = await _first_step_view(
        state.model_copy(
            update={"steps": (state.steps[0].model_copy(update={"execution": None}),)}
        )
    )
    assert step.inference_ms is None
    assert step.exec_ms is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case_value_1",),
    [
        pytest.param(1, id="step_view_carries_the_recorded_namespace_change_counts"),
        pytest.param(0, id="step_view_states_a_recorded_zero_namespace_change"),
    ],
)
async def test_step_view_carries_the_recorded_namespace_change_counts(
    case_value_1: int,
) -> None:
    step = await _first_step_view(
        _timed_state(
            decision=None,
            execution_ms=1.0,
            namespace_change_counts=StepNamespaceChangeCounts(
                variables=case_value_1, functions=0, handles=case_value_1
            ),
        )
    )
    assert step.namespace_change_counts is not None
    assert step.namespace_change_counts.variables == case_value_1
    assert step.namespace_change_counts.functions == 0
    assert step.namespace_change_counts.handles == case_value_1


@pytest.mark.anyio
async def test_step_view_states_absent_namespace_change_counts_rather_than_zero() -> (
    None
):
    step = await _first_step_view(
        _timed_state(decision=None, execution_ms=1.0, namespace_change_counts=None)
    )
    assert step.namespace_change_counts is None


@pytest.mark.anyio
async def test_execution_duration_is_reported_without_any_syscall() -> None:
    step = await _first_step_view(_timed_state(decision=None, execution_ms=30000.0))
    assert step.exec_ms == 30000
    assert step.inference_ms is None


@pytest.mark.anyio
async def test_step_view_reports_the_retry_attempt_ordinal() -> None:
    base = _state()
    state = base.model_copy(
        update={
            "steps": (base.steps[0].model_copy(update={"attempt": AttemptOrdinal(2)}),)
        }
    )
    step = await _first_step_view(state)
    assert step.attempt == 2


@pytest.mark.anyio
async def test_tool_call_reports_duration_error_and_unknown_outcome_certainty() -> None:
    base = _state()
    state = base.model_copy(
        update={
            "steps": (
                base.steps[0].model_copy(
                    update={
                        "execution": StepExecutionRecord(
                            execution_ms=0.0,
                            runtime_context=runtime_context(
                                context_id=CONTEXT_ID,
                                run_id=RUN_ID,
                                step_id=StepId("step-1"),
                            ),
                            canonical_code="value = 1\n",
                            execution_result=None,
                            text_output="unused",
                            tool_calls=(
                                ToolCallRecord(
                                    tool_name="db.write",
                                    invocation_key="tool-1",
                                    parent_invocation_key=None,
                                    args={},
                                    result=None,
                                    duration_ms=400.0,
                                    error="the sandbox process did not confirm the write before restart",
                                ),
                            ),
                        )
                    }
                ),
            )
        }
    )
    step = await _first_step_view(state)
    assert len(step.tool_calls) == 1
    call = step.tool_calls[0]
    assert call.duration_ms == 400
    assert (
        call.error_summary
        == "the sandbox process did not confirm the write before restart"
    )
    assert call.outcome_certainty is OperationOutcomeCertainty.TERMINAL_RESULT


def _tool_call_step_state(record: ToolCallRecord) -> ContextState:
    base = _state()
    return base.model_copy(
        update={
            "steps": (
                base.steps[0].model_copy(
                    update={
                        "execution": StepExecutionRecord(
                            execution_ms=0.0,
                            runtime_context=runtime_context(
                                context_id=CONTEXT_ID,
                                run_id=RUN_ID,
                                step_id=StepId("step-1"),
                            ),
                            canonical_code="value = 1\n",
                            execution_result=None,
                            text_output="unused",
                            tool_calls=(record,),
                        )
                    }
                ),
            )
        }
    )


@pytest.mark.anyio
async def test_tool_call_payloads_are_bounded_canonical_json() -> None:
    state = _tool_call_step_state(
        ToolCallRecord(
            tool_name="browser.goto",
            invocation_key="tool-1",
            args={"url": "https://a.example/p/119"},
            result={"ok": True, "title": "价格"},
            duration_ms=0.375,
            error=None,
        )
    )
    step = await _first_step_view(state)
    call = step.tool_calls[0]
    assert call.invocation_key == "tool-1"
    assert call.duration_ms == 0.375
    assert call.args_excerpt == '{"url":"https://a.example/p/119"}'
    assert call.result_excerpt == '{"ok":true,"title":"价格"}'


@pytest.mark.anyio
async def test_tool_call_payload_beyond_the_bound_is_excerpted() -> None:
    state = _tool_call_step_state(
        ToolCallRecord(
            tool_name="db.read",
            invocation_key="tool-2",
            args={"rows": ["r" * 40 for _ in range(64)]},
            result=None,
            duration_ms=12.0,
            error=None,
        )
    )
    step = await _first_step_view(state)
    call = step.tool_calls[0]
    full_args = canonical_json({"rows": ["r" * 40 for _ in range(64)]})
    assert call.args_excerpt.endswith("…>")
    assert len(call.args_excerpt) < len(full_args)
    assert call.args_excerpt == trunc_repr(full_args, VALUE_EXCERPT_CHARS)
    assert call.result_excerpt == "null"


@pytest.mark.anyio
async def test_a_tool_call_excerpt_reads_a_long_text_marker() -> None:
    marker = LongTextMarker(
        long_text=LongTextMarkerBody(
            ref=PythonValueRef(python_value_id=PythonValueId("e" * 64)),
            total_characters=32001,
            display="folded-display",
        )
    )
    result = {"stdout": marker.model_dump(mode="json"), "exit_code": 0}
    state = _tool_call_step_state(
        ToolCallRecord(
            tool_name="shell.get",
            invocation_key="tool-3",
            args={},
            result=result,
            duration_ms=1.0,
            error=None,
        )
    )
    step = await _first_step_view(state)
    call = step.tool_calls[0]
    displayed = project_long_text_displays(result)
    assert call.result_excerpt == trunc_repr(
        canonical_json(displayed), VALUE_EXCERPT_CHARS
    )


def _tool_syscall(
    *, operation_id: str, tool_name: str, invocation_key: str | None, terminal_at: float
) -> OperationRecord:
    return OperationRecord(
        operation_id=OperationId(operation_id),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName("browser.goto"),
            result_authority=MessageAuthority.RUNTIME,
            tool_name=tool_name,
            invocation_key=invocation_key,
            arguments={},
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        requested_at=OccurredAt(3.5),
        deadline_at=OccurredAt(60.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"{operation_id}:succeeded"),
        terminal_at=OccurredAt(terminal_at),
        result=SyscallResult(value={"title": "late"}),
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
    )


def _settled_step_with_calls(
    calls: tuple[ToolCallRecord, ...], operations: tuple[OperationRecord, ...]
) -> ContextState:
    base = _tool_call_step_state(calls[0]).model_copy(
        update={"operations": OperationState(operations=operations)}
    )
    step = base.steps[0]
    return base.model_copy(
        update={
            "steps": (
                step.model_copy(
                    update={
                        "execution": StepExecutionRecord(
                            execution_ms=0.0,
                            runtime_context=runtime_context(
                                context_id=CONTEXT_ID,
                                run_id=RUN_ID,
                                step_id=StepId("step-1"),
                            ),
                            canonical_code="value = 1\n",
                            execution_result=None,
                            text_output="unused",
                            tool_calls=calls,
                        ),
                        "terminal": StepTerminal(
                            kind=StepTerminalKind.COMPLETED,
                            output=StepOutput(value=python_value_ref("step-output")),
                            error=None,
                        ),
                        "terminal_message_id": MessageId("step-terminal"),
                        "terminal_at": OccurredAt(10.0),
                    }
                ),
            )
        }
    )


def _repeated_calls() -> tuple[ToolCallRecord, ...]:
    return tuple(
        ToolCallRecord(
            tool_name="browser.goto",
            invocation_key=key,
            args={"url": f"https://a.example/{key}"},
            result=None,
            duration_ms=5.0,
            error=None,
        )
        for key in ("tool-a", "tool-b", "tool-c")
    )


@pytest.mark.anyio
async def test_a_late_tool_result_reaches_the_exact_call_that_raised_it() -> None:
    state = _settled_step_with_calls(
        _repeated_calls(),
        (
            _tool_syscall(
                operation_id="op-late",
                tool_name="browser.goto",
                invocation_key="tool-b",
                terminal_at=42.0,
            ),
        ),
    )
    step = await _first_step_view(state)
    by_key = {call.invocation_key: call for call in step.tool_calls}
    assert by_key["tool-a"].async_results == ()
    assert by_key["tool-c"].async_results == ()
    assert step.unattributed_async_results == ()
    late = by_key["tool-b"].async_results
    assert len(late) == 1
    assert late[0].operation_id == "op-late"
    assert late[0].outcome is OperationOutcome.SUCCEEDED
    assert late[0].outcome_certainty is OperationOutcomeCertainty.TERMINAL_RESULT
    assert late[0].excerpt == build_value_excerpt(
        {"title": "late"}, VALUE_EXCERPT_CHARS
    )
    assert late[0].settled_at == 42.0


@pytest.mark.anyio
async def test_a_late_result_without_an_invocation_stays_at_step_level() -> None:
    state = _settled_step_with_calls(
        _repeated_calls(),
        (
            _tool_syscall(
                operation_id="op-legacy",
                tool_name="browser.goto",
                invocation_key=None,
                terminal_at=42.0,
            ),
        ),
    )
    step = await _first_step_view(state)
    assert all(call.async_results == () for call in step.tool_calls)
    assert len(step.unattributed_async_results) == 1
    assert step.unattributed_async_results[0].operation_id == "op-legacy"


@pytest.mark.anyio
async def test_a_tool_syscall_settled_inside_its_step_is_not_a_late_result() -> None:
    state = _settled_step_with_calls(
        _repeated_calls(),
        (
            _tool_syscall(
                operation_id="op-sync",
                tool_name="browser.goto",
                invocation_key="tool-b",
                terminal_at=9.0,
            ),
        ),
    )
    step = await _first_step_view(state)
    assert all(call.async_results == () for call in step.tool_calls)
    assert step.unattributed_async_results == ()


@pytest.mark.anyio
async def test_one_call_may_be_answered_more_than_once() -> None:
    state = _settled_step_with_calls(
        _repeated_calls(),
        (
            _tool_syscall(
                operation_id="op-first",
                tool_name="browser.goto",
                invocation_key="tool-c",
                terminal_at=20.0,
            ),
            _tool_syscall(
                operation_id="op-second",
                tool_name="browser.goto",
                invocation_key="tool-c",
                terminal_at=30.0,
            ),
        ),
    )
    step = await _first_step_view(state)
    by_key = {call.invocation_key: call for call in step.tool_calls}
    assert [item.operation_id for item in by_key["tool-c"].async_results] == [
        "op-first",
        "op-second",
    ]


@pytest.mark.anyio
async def test_tool_call_projects_the_source_line_that_issued_it() -> None:
    state = _tool_call_step_state(
        ToolCallRecord(
            tool_name="browser.goto",
            invocation_key="tool-3",
            args={},
            result=None,
            duration_ms=1.0,
            error=None,
            source_line=2,
        )
    )
    step = await _first_step_view(state)
    assert step.tool_calls[0].source_line == 2


@pytest.mark.anyio
async def test_tool_call_recorded_without_a_source_line_projects_none() -> None:
    state = _tool_call_step_state(
        ToolCallRecord(
            tool_name="browser.goto",
            invocation_key="tool-4",
            args={},
            result=None,
            duration_ms=1.0,
            error=None,
        )
    )
    step = await _first_step_view(state)
    assert step.tool_calls[0].source_line is None


@pytest.mark.anyio
async def test_step_full_context_reports_itemized_namespace_diff_from_own_observation() -> (
    None
):
    previous_snapshot = _agent_prompt_snapshot(
        user_content='{"text":"previous"}'
    ).model_copy(
        update={
            "namespace_observation": AgentDataPlaneNamespaceObservation(
                functions=(),
                handles=(
                    AgentDataPlaneHandleObservation(
                        public_path="browser",
                        handle_type="BrowserSession",
                        lifecycle_kind=HandleLifecycleKind.RESOURCE,
                        state=HandleStateResult(
                            kind="browser",
                            identity={},
                            reference=ReferenceState.PRESENT,
                            session=SessionState.OPEN,
                            summary="ready",
                        ),
                    ),
                    AgentDataPlaneHandleObservation(
                        public_path="job",
                        handle_type="ShellInvocationHandle",
                        lifecycle_kind=HandleLifecycleKind.RESOURCE,
                        state=HandleStateResult(
                            kind="shell_invocation",
                            identity={"operation_id": "handle:shell:job-1:1"},
                            reference=ReferenceState.PRESENT,
                            result=ResultState.COMPLETED,
                            summary="shell_invocation handle is present,completed",
                        ),
                        operation=AgentDataPlaneHandleOperation(
                            outcome=OperationOutcome.SUCCEEDED,
                            elapsed_seconds=24,
                            deadline_seconds=120,
                            read=False,
                        ),
                    ),
                ),
                variables=(
                    AgentDataPlaneVariable(
                        public_path="raw_path",
                        value_type="str",
                        bounded_value_excerpt="'cal/dark_001.fits'",
                        estimated_bytes=8,
                    ),
                ),
                variable_memory_total_bytes=8,
            )
        }
    )
    current_snapshot = _agent_prompt_snapshot(
        user_content='{"text":"current"}'
    ).model_copy(
        update={
            "namespace_observation": AgentDataPlaneNamespaceObservation(
                functions=(),
                handles=(
                    AgentDataPlaneHandleObservation(
                        public_path="browser",
                        handle_type="BrowserSession",
                        lifecycle_kind=HandleLifecycleKind.RESOURCE,
                        state=HandleStateResult(
                            kind="browser",
                            identity={},
                            reference=ReferenceState.PRESENT,
                            session=SessionState.CRASHED,
                            summary="crashed after runtime replacement",
                        ),
                    ),
                    AgentDataPlaneHandleObservation(
                        public_path="job",
                        handle_type="ShellInvocationHandle",
                        lifecycle_kind=HandleLifecycleKind.RESOURCE,
                        state=HandleStateResult(
                            kind="shell_invocation",
                            identity={"operation_id": "handle:shell:job-1:1"},
                            reference=ReferenceState.PRESENT,
                            result=ResultState.COMPLETED,
                            summary="shell_invocation handle is present,completed",
                        ),
                    ),
                ),
                variables=(
                    AgentDataPlaneVariable(
                        public_path="raw_path",
                        value_type="str",
                        bounded_value_excerpt="'cal/dark_002.fits'",
                        estimated_bytes=8,
                    ),
                    AgentDataPlaneVariable(
                        public_path="count",
                        value_type="int",
                        bounded_value_excerpt="15",
                        estimated_bytes=2,
                    ),
                    *(
                        AgentDataPlaneVariable(
                            public_path=f"large_{index:03d}",
                            value_type="str",
                            bounded_value_excerpt="'" + "x" * 80 + "'",
                            estimated_bytes=80,
                        )
                        for index in range(80)
                    ),
                ),
                variable_memory_total_bytes=10,
            )
        }
    )
    current_prompt_snapshot = current_snapshot.model_copy(
        update={"namespace_observation": previous_snapshot.namespace_observation}
    )
    base = _state()
    previous_step = base.steps[0].model_copy(
        update={
            "step_id": StepId("step-0"),
            "seq": StepSeq(0),
            "terminal_message_id": MessageId("step-0-completed"),
            "terminal_at": OccurredAt(2.0),
        }
    )
    current_step = base.steps[0].model_copy(
        update={
            "step_id": StepId("step-1"),
            "seq": StepSeq(1),
            "started_at": OccurredAt(3.0),
            "execution": StepExecutionRecord(
                execution_ms=0.0,
                runtime_context=runtime_context(
                    context_id=CONTEXT_ID,
                    run_id=RUN_ID,
                    step_id=StepId("step-1"),
                    step_index=1,
                ),
                canonical_code="result = 1",
                execution_result=StepOutput(value=python_value_ref("step-output")),
                text_output="",
                namespace_observation=StepNamespaceObservation.from_agent_observation(
                    current_snapshot.namespace_observation
                ),
            ),
        }
    )
    state = base.model_copy(
        update={
            "steps": (previous_step, current_step),
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED, snapshot=previous_snapshot
                    ).model_copy(
                        update={
                            "operation_id": _decision_id("step-0"),
                            "origin": StepOperationOrigin(step_id=StepId("step-0")),
                        }
                    ),
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED,
                        snapshot=current_prompt_snapshot,
                    ).model_copy(
                        update={
                            "operation_id": _decision_id("step-1"),
                            "origin": StepOperationOrigin(step_id=StepId("step-1")),
                        }
                    ),
                )
            ),
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.variables_diff is not None
    variable_kinds = {
        item.public_path: item.kind.value for item in context.variables_diff.items
    }
    assert variable_kinds["raw_path"] == "changed"
    assert variable_kinds["count"] == "added"
    assert len(variable_kinds) == 82
    assert variable_kinds["large_079"] == "added"
    changed = next(
        item for item in context.variables_diff.items if item.public_path == "raw_path"
    )
    assert changed.previous_excerpt == "'cal/dark_001.fits'"
    assert changed.current_excerpt == "'cal/dark_002.fits'"
    assert context.handles_diff is not None
    assert len(context.handles_diff.items) == 1
    handle_delta = context.handles_diff.items[0]
    assert handle_delta.public_path == "browser"
    assert handle_delta.kind.value == "changed"
    assert handle_delta.previous is not None
    assert handle_delta.current is not None
    assert handle_delta.previous.state.session is SessionState.OPEN
    assert handle_delta.current.state.session is SessionState.CRASHED
    assert handle_delta.current.state.summary == "crashed after runtime replacement"


@pytest.mark.anyio
async def test_step_full_context_states_old_namespace_diff_as_unavailable() -> None:
    base = _state()
    snapshot = _agent_prompt_snapshot(user_content='{"text":"current"}')
    step = base.steps[0].model_copy(
        update={
            "execution": StepExecutionRecord(
                execution_ms=0.0,
                runtime_context=runtime_context(
                    context_id=CONTEXT_ID,
                    run_id=RUN_ID,
                    step_id=StepId("step-1"),
                    step_index=0,
                ),
                canonical_code="result = 1",
                execution_result=StepOutput(value=python_value_ref("step-output")),
                text_output="",
            ),
            "terminal_message_id": MessageId("step-completed"),
            "terminal_at": OccurredAt(2.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
                namespace_manifest_sha256=NamespaceManifestChecksum("1" * 64),
            ),
        }
    )
    state = base.model_copy(
        update={
            "steps": (step,),
            "operations": OperationState(
                operations=(_recorded_prompt_operation(snapshot=snapshot),)
            ),
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.availability.value == "available"
    assert context.variables_diff is None
    assert context.handles_diff is None
    assert (
        context.namespace_diff_unavailable_reason.value
        == "recorded_before_own_observation"
    )


@pytest.mark.anyio
async def test_step_full_context_states_unpublished_namespace_as_unavailable() -> None:
    base = _state()
    snapshot = _agent_prompt_snapshot(user_content='{"text":"current"}')
    step = base.steps[0].model_copy(
        update={
            "execution": StepExecutionRecord(
                execution_ms=0.0,
                runtime_context=runtime_context(
                    context_id=CONTEXT_ID,
                    run_id=RUN_ID,
                    step_id=StepId("step-1"),
                    step_index=0,
                ),
                canonical_code="result = 1",
                execution_result=StepOutput(value=python_value_ref("step-output")),
                text_output="",
            ),
            "terminal_message_id": MessageId("step-completed"),
            "terminal_at": OccurredAt(2.0),
            "terminal": StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=python_value_ref("step-output")),
                error=None,
            ),
        }
    )
    state = base.model_copy(
        update={
            "steps": (step,),
            "operations": OperationState(
                operations=(_recorded_prompt_operation(snapshot=snapshot),)
            ),
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    assert context.variables_diff is None
    assert context.handles_diff is None
    assert (
        context.namespace_diff_unavailable_reason.value
        == "namespace_generation_not_published"
    )


def _posting_syscall(
    *, operation_id: str, invocation_key: str | None, committed: tuple[MessageId, ...]
) -> OperationRecord:
    return OperationRecord(
        operation_id=OperationId(operation_id),
        origin=StepOperationOrigin(step_id=StepId("step-1")),
        request=SyscallRequest(
            name=SyscallName("communication.collect_input"),
            result_authority=MessageAuthority.RUNTIME,
            tool_name="browser.goto",
            invocation_key=invocation_key,
            arguments={},
        ),
        request_message_id=MessageId(f"{operation_id}:requested"),
        requested_at=OccurredAt(3.5),
        deadline_at=OccurredAt(60.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"{operation_id}:succeeded"),
        terminal_at=OccurredAt(4.0),
        result=SyscallResult(
            value={"request_message_id": str(committed[0])} if committed else {},
            committed_message_ids=committed,
        ),
        context_id=CONTEXT_ID,
        run_id=RUN_ID,
    )


@pytest.mark.anyio
async def test_a_tool_call_names_the_message_it_sent() -> None:
    state = _settled_step_with_calls(
        _repeated_calls(),
        (
            _posting_syscall(
                operation_id="op-post",
                invocation_key="tool-b",
                committed=(MessageId("interaction-request-1"),),
            ),
        ),
    )
    step = await _first_step_view(state)
    by_key = {call.invocation_key: call for call in step.tool_calls}
    assert by_key["tool-b"].committed_message_ids == (
        MessageId("interaction-request-1"),
    )
    assert by_key["tool-a"].committed_message_ids == ()
    assert by_key["tool-c"].committed_message_ids == ()


@pytest.mark.anyio
async def test_a_call_that_sent_two_messages_names_both_in_commit_order() -> None:
    committed = (MessageId("approval-1"), MessageId("approval-2"))
    state = _settled_step_with_calls(
        _repeated_calls(),
        (
            _posting_syscall(
                operation_id="op-access", invocation_key="tool-a", committed=committed
            ),
        ),
    )
    step = await _first_step_view(state)
    by_key = {call.invocation_key: call for call in step.tool_calls}
    assert by_key["tool-a"].committed_message_ids == committed


@pytest.mark.anyio
async def test_a_post_naming_no_invocation_reaches_no_call() -> None:
    state = _settled_step_with_calls(
        _repeated_calls(),
        (
            _posting_syscall(
                operation_id="op-loose",
                invocation_key=None,
                committed=(MessageId("orphan-post"),),
            ),
        ),
    )
    step = await _first_step_view(state)
    assert all(call.committed_message_ids == () for call in step.tool_calls)


def _third_party_snapshot(body: str) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        dashboard_assembly=None,
        current_visible_messages=(),
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content='{"base_instructions":["Be exact."]}',
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Run",
                    body='[Run]\n{"description":"Work"}',
                    placement=SectionPlacement.DEFINITION,
                ),
                AgentDataPlaneSection(
                    kind=_THIRD_PARTY_KIND,
                    title="Deployment Rules (deploy-rules)",
                    body=body,
                    placement=SectionPlacement.DEFINITION,
                ),
            )
        ),
        retained_turns=(),
        current_mailbox_content='{"text":"hello"}',
        current_inbox_message_ids=(MessageId("input-1"),),
        timezone_policy=TimezonePolicy(),
    )


def _two_step_state(
    *, previous: AgentPromptSnapshot, current: AgentPromptSnapshot
) -> ContextState:
    base = _state()
    first = base.steps[0]
    second = first.model_copy(
        update={
            "step_id": StepId("step-2"),
            "seq": StepSeq(1),
            "started_message_id": MessageId("step-started-2"),
            "started_at": OccurredAt(5.0),
        }
    )
    previous_operation = _recorded_prompt_operation(
        snapshot=previous, operation_id="decision-previous", step_id=StepId("step-1")
    )
    current_operation = _recorded_prompt_operation(
        snapshot=current, step_id=StepId("step-2")
    )
    return base.model_copy(
        update={
            "steps": (first, second),
            "operations": OperationState(
                operations=(previous_operation, current_operation)
            ),
        }
    )


@pytest.mark.anyio
async def test_step_full_context_decodes_a_recorded_third_party_section_kind() -> None:
    state = _two_step_state(
        previous=_third_party_snapshot("Promote only on green."),
        current=_third_party_snapshot("Never promote on a Friday."),
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-2")
        )
    ).unwrap()
    assert context.availability is DashboardStepContextAvailability.AVAILABLE
    assert context.data_plane_sections is not None
    assert [section.kind for section in context.data_plane_sections] == [
        AgentDataPlaneSectionKind.CONTEXT,
        _THIRD_PARTY_KIND,
    ]
    assert (
        context.data_plane_sections
        == _third_party_snapshot("Never promote on a Friday.").data_plane_sections
    )
    assert context.prompt_composition.data_plane.character_delta != 0


def _cache_prefix_snapshot(
    *,
    contract_version: int = AGENT_PROMPT_CONTRACT_VERSION,
    include_code_history: bool,
    retained: tuple[AgentGenerationTurn, ...] = (),
) -> AgentPromptSnapshot:
    sections: tuple[AgentDataPlaneSection, ...] = (
        AgentDataPlaneSection(
            kind=AgentDataPlaneSectionKind.CONTEXT,
            title="Run",
            body='[Run]\n{"description":"Work"}',
            placement=SectionPlacement.DEFINITION,
        ),
    )
    if include_code_history:
        sections = (
            *sections,
            AgentDataPlaneSection(
                kind=AgentDataPlaneSectionKind.CODE_HISTORY,
                title="Code History",
                body="```python\n<entry 0>\n```",
                placement=SectionPlacement.DEFINITION,
            ),
            AgentDataPlaneSection(
                kind="deployment_rules",
                title="Deployment Rules",
                body="[Deployment Rules]\ncontributed rules",
                placement=SectionPlacement.DEFINITION,
            ),
        )
    return AgentPromptSnapshot(
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        dashboard_assembly=None,
        current_visible_messages=(),
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        contract_version=contract_version,
        static_prompt_content='{"base_instructions":["Be exact."]}',
        context_prefix=ContextPrefix(sections=sections),
        retained_turns=retained,
        current_mailbox_content='{"text":"hello"}',
        current_inbox_message_ids=(MessageId("input-1"),),
        timezone_policy=TimezonePolicy(),
    )


async def _composition_for(
    snapshot: AgentPromptSnapshot,
) -> DashboardPromptCompositionView:
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _recorded_prompt_operation(
                        outcome=OperationOutcome.SUCCEEDED, snapshot=snapshot
                    ),
                )
            )
        }
    )
    source = _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
    context = (
        await ContextStepQueries(source).full_context(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    composition = context.prompt_composition
    assert composition is not None
    return composition


@pytest.mark.anyio
async def test_prompt_composition_states_both_boundaries_from_the_kernel_projection() -> (
    None
):
    snapshot = _cache_prefix_snapshot(include_code_history=True)
    cache_prefix = agent_prompt_cache_prefix(snapshot)
    assert cache_prefix is not None
    assert cache_prefix.extended_prompt_characters is not None
    composition = await _composition_for(snapshot)
    assert composition.stable_prefix_characters == cache_prefix.stable_prompt_characters
    assert (
        composition.extended_prefix_characters
        == cache_prefix.extended_prompt_characters
    )
    assert composition.extended_prefix_characters is not None
    assert composition.stable_prefix_characters is not None
    assert composition.extended_prefix_characters > composition.stable_prefix_characters
    assert cache_prefix.retained_tail_prompt_characters is None
    assert composition.retained_tail_characters is None


@pytest.mark.anyio
async def test_prompt_composition_has_no_extended_boundary_without_code_history() -> (
    None
):
    snapshot = _cache_prefix_snapshot(include_code_history=False)
    composition = await _composition_for(snapshot)
    assert composition.stable_prefix_characters is not None
    assert composition.extended_prefix_characters is None
    assert composition.retained_tail_characters is None


@pytest.mark.anyio
async def test_variable_attribution_names_writer_reader_and_scope_on_native_step() -> (
    None
):
    base = _state()
    a = resident_variable("a", estimated_bytes=8)
    b = AgentDataPlaneVariable(
        public_path="b", value_type="int", bounded_value_excerpt="4", estimated_bytes=4
    )
    observations = (
        AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(a,), variable_memory_total_bytes=8
        ),
        AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(a, b),
            variable_memory_total_bytes=12,
            read_public_paths=("a",),
        ),
        AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=(
                b.model_copy(
                    update={"bounded_value_excerpt": "16", "estimated_bytes": 16}
                ),
            ),
            variable_memory_total_bytes=16,
        ),
    )
    steps = tuple(
        base.steps[0].model_copy(
            update={
                "step_id": StepId(f"attribution-{index}"),
                "seq": StepSeq(index),
                "started_at": OccurredAt(10.0 * (index + 1)),
            }
        )
        for index in range(3)
    )
    operations = tuple(
        _recorded_prompt_operation(
            snapshot=_agent_prompt_snapshot().model_copy(
                update={"namespace_observation": observation}
            ),
            operation_id=f"attribution-{index}",
            step_id=step.step_id,
        )
        for index, (step, observation) in enumerate(
            zip(steps, observations, strict=True)
        )
    )
    state = base.model_copy(
        update={"steps": steps, "operations": OperationState(operations=operations)}
    )
    context = (
        await ContextStepQueries(
            _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
        ).full_context(_call_context(), CONTEXT_ID, RUN_ID, steps[-1].step_id)
    ).unwrap()
    assert context.variable_attribution is not None
    by_path = {entry.public_path: entry for entry in context.variable_attribution}
    first = by_path["a"]
    assert first.created is not None and first.created.step_seq == 0
    assert first.last_written is not None and first.last_written.step_seq == 0
    assert first.write_step_count == 1
    assert first.removed is not None and first.removed.step_seq == 2
    assert [ref.step_seq for ref in first.read_steps] == [1]
    second = by_path["b"]
    assert second.created is not None and second.created.step_seq == 1
    assert second.last_written is not None and second.last_written.step_seq == 2
    assert second.write_step_count == 2
    assert second.removed is None
    assert second.read_steps == ()


@pytest.mark.anyio
@pytest.mark.parametrize("with_usage", [False, True])
async def test_prompt_composition_token_shares_preserve_usage_absence(
    with_usage: bool,
) -> None:
    completion = ModelCompletion(
        content="answer",
        finish_reason="stop",
        usage=UsageMetrics(input_tokens=102, output_tokens=20, total_tokens=122)
        if with_usage
        else UsageMetrics(),
    )
    snapshot = _agent_prompt_snapshot()
    operation = _recorded_prompt_operation(
        snapshot=snapshot, outcome=OperationOutcome.SUCCEEDED, completion=completion
    )
    state = _state().model_copy(
        update={"operations": OperationState(operations=(operation,))}
    )
    context = (
        await ContextStepQueries(
            _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
        ).full_context(_call_context(), CONTEXT_ID, RUN_ID, StepId("step-1"))
    ).unwrap()
    composition = context.prompt_composition
    assert composition is not None
    shares = (
        composition.static_prompt.estimated_tokens,
        composition.data_plane.estimated_tokens,
        composition.control_plane.estimated_tokens,
    )
    if with_usage:
        assert all(isinstance(share, int) for share in shares)
        assert sum(share for share in shares if share is not None) == 102
    else:
        assert shares == (None, None, None)


@pytest.mark.anyio
async def test_empty_retained_turn_breakdown_is_measured_and_sums_to_control_plane() -> (
    None
):
    composition = await _composition_for(_agent_prompt_snapshot(user_content="now"))
    assert composition.retained_turns == ()
    assert composition.current_mailbox_characters == 3
    assert composition.separator_characters == 0
    assert composition.control_plane.characters == 3
    inherited = DashboardPromptCompositionView.model_validate(
        {
            "static_prompt": {"characters": 4, "character_delta": 4},
            "data_plane": {"characters": 8, "character_delta": 8},
            "control_plane": {"characters": 3, "character_delta": 3},
        }
    )
    assert inherited.retained_turns is None
    assert inherited.current_mailbox_characters is None
    assert inherited.separator_characters is None
    assert inherited.control_plane.characters == 3


@pytest.mark.anyio
@pytest.mark.parametrize("position", [0, 1])
async def test_step_without_wake_input_distinguishes_initial_and_continuation(
    position: int,
) -> None:
    """A Step is its Run's initial Step by the Run's own Step list."""

    base = _state()
    first = base.steps[0].model_copy(
        update={
            "inbox_message_ids": (MessageId("prior-output"),),
            "wake_message_ids": (),
        }
    )
    second = first.model_copy(update={"step_id": StepId("step-2"), "seq": StepSeq(1)})
    state = base.model_copy(update={"steps": (first, second)})
    selected = state.steps[position]
    view = (
        await ContextStepQueries(
            _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
        ).summary(_call_context(), CONTEXT_ID, RUN_ID, selected.step_id)
    ).unwrap()
    assert view.wake_trigger is not None
    assert view.wake_trigger.categories == ()
    assert view.wake_trigger.inputs == ()
    assert view.wake_trigger.entry_state.value == (
        "initial" if position == 0 else "continuation"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("kind", "preview"),
    [
        ("retry", "The previous attempt failed; retrying."),
        ("handle", "A Handle this Run was waiting on became ready."),
        ("plugin", "A Plugin tool Run's result arrived; continue the Run."),
    ],
)
async def test_system_wake_previews_explain_the_recorded_cause(
    kind: str, preview: str
) -> None:
    base = _state()
    payload: BaseModel
    if kind == "retry":
        name = STEP_EXIT_RECORDED
        payload = StepExitRecorded(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=StepId("prior"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="bad input"),
                    agent_sentence="bad input",
                    location="agent_code:1",
                ),
                failure_origin=StepFailureOrigin.LIVE,
            ),
            execution=None,
            transition=RunContinue(),
            phase=RunPhase.RUNNING,
        )
    elif kind == "handle":
        name = HANDLE_READY
        payload = HandleReady(
            operation_id=OperationId("ready-operation"),
            context_id=CONTEXT_ID,
            owner_run_id=RUN_ID,
            identity=ContextGoalIdentity(
                context_id=CONTEXT_ID,
            ),
            operation="run",
            status=OperationOutcome.SUCCEEDED,
        )
    else:
        name = parse_message_name("plugin.report.tool_result")
        payload = SyscallSucceeded(
            operation_id=OperationId("plugin-operation"),
            result=SyscallResult(value={"ok": True}),
        )
    message = Message(
        meta=MessageMeta(
            id=MessageId("wake-1"),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:wake"),
            ),
            at=OccurredAt(2),
        ),
        data=payload,
    )
    step = base.steps[0].model_copy(
        update={
            "wake_message_ids": (message.meta.id,),
            "inbox_message_ids": (message.meta.id,),
        }
    )
    source = _reads(
        base.model_copy(update={"steps": (step,)}),
        (LogPosition(1), SchemaVersion(1), message),
    )
    view = (
        await ContextStepQueries(source).summary(
            _call_context(), CONTEXT_ID, RUN_ID, step.step_id
        )
    ).unwrap()
    assert view.wake_trigger is not None
    assert view.wake_trigger.categories == ("system",)
    assert view.wake_trigger.inputs[0].sender == "system"
    assert view.wake_trigger.inputs[0].preview == preview


@pytest.mark.anyio
async def test_wake_inputs_resolve_communication_sender_and_preserve_admitted_order() -> (
    None
):
    base = _state()
    sender = dashboard_endpoint_id(str(CONTEXT_ID))
    posted = tuple(
        PostedCommunicationMessage(
            message_id=MessageId(f"input-{index}"),
            channel_id=ChannelId("operator:long-context"),
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=(),
            reply_to=None,
            occurred_at=OccurredAt(float(index)),
            origin=None,
        )
        for index, text in ((1, "connect my feishu"), (2, "second message"))
    )
    endpoints = tuple(
        endpoint.model_copy(
            update={
                "endpoint": endpoint.endpoint.model_copy(
                    update={
                        "descriptor": endpoint.endpoint.descriptor.model_copy(
                            update={"name": "Ada"}
                        )
                    }
                )
            }
        )
        if endpoint.endpoint.endpoint_id == sender
        else endpoint
        for endpoint in base.communication.endpoints
    )
    communication = base.communication.model_copy(
        update={"endpoints": endpoints, "messages": posted}
    )
    step = base.steps[0].model_copy(
        update={
            "inbox_message_ids": tuple(item.message_id for item in posted),
            "wake_message_ids": tuple(item.message_id for item in posted),
        }
    )
    state = base.model_copy(update={"communication": communication, "steps": (step,)})
    log = {
        item.message_id: Message(
            meta=_message().meta.model_copy(
                update={"id": item.message_id, "at": item.occurred_at}
            ),
            data=MessagePosted(
                channel_id=item.channel_id,
                sender_endpoint_id=sender,
                content=item.content,
                attachments=(),
                origin=None,
            ),
        )
        for item in posted
    }
    source = LongContextStepReads(LongContext(state=state, log=log))
    view = (
        await ContextStepQueries(source).summary(
            _call_context(), CONTEXT_ID, RUN_ID, step.step_id
        )
    ).unwrap()
    assert view.wake_trigger is not None
    assert view.wake_trigger.categories == ("im_dashboard",)
    assert [item.message_id for item in view.wake_trigger.inputs] == [
        item.message_id for item in posted
    ]
    assert [item.sender for item in view.wake_trigger.inputs] == ["Ada", "Ada"]
    assert [item.preview for item in view.wake_trigger.inputs] == [
        "connect my feishu",
        "second message",
    ]


@pytest.mark.anyio
async def test_work_transitions_keep_committed_create_start_revision_and_exact_tool_attribution() -> (
    None
):
    base = _state()
    identity = WorkItemId("work:recorded")
    item = WorkItemRecord(
        work_item_id=identity,
        context_id=CONTEXT_ID,
        created_by_run_id=RUN_ID,
        goal="Ship the report",
        phase=WorkPhase.ACTIVE,
    )
    operations = tuple(
        OperationRecord(
            operation_id=OperationId(f"work:{index}"),
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            origin=StepOperationOrigin(step_id=StepId("step-1")),
            request=SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                arguments=arguments,
            ),
            request_message_id=MessageId(f"work:{index}:requested"),
            requested_at=OccurredAt(3.1 + index),
            deadline_at=OccurredAt(60),
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            terminal_message_id=MessageId(f"work:{index}:settled"),
            terminal_at=OccurredAt(3.2 + index),
            result=SyscallResult(value={"work_item_id": str(identity)}),
        )
        for index, (name, arguments) in enumerate(
            (
                ("work.create", {"goal": "Ship the report", "refs": []}),
                ("work.start", {"work_item_id": str(identity)}),
                (
                    "work.update",
                    {"work_item_id": str(identity), "goal": "Ship the revised report"},
                ),
            )
        )
    )
    execution = StepExecutionRecord(
        execution_ms=0.0,
        runtime_context=runtime_context(
            context_id=CONTEXT_ID, run_id=RUN_ID, step_id=StepId("step-1")
        ),
        canonical_code="report = publish(report)",
        execution_result=None,
        text_output="",
        tool_calls=(
            ToolCallRecord(
                tool_name="report.publish",
                invocation_key="publish-1",
                args={"work_item_id": str(identity)},
                result={"ok": True},
                duration_ms=0.375,
            ),
            ToolCallRecord(
                tool_name="unattributed.read",
                invocation_key="read-1",
                args={},
                result=None,
                duration_ms=4,
                error="read failed",
            ),
        ),
    )
    step = base.steps[0].model_copy(update={"execution": execution})
    state = base.model_copy(
        update={
            "steps": (step,),
            "operations": OperationState(operations=operations),
            "work": WorkState(items=(item,)),
        }
    )
    view = await _first_step_view(state)
    assert [
        (link.work_item_id, link.transition.value)
        for link in view.work_item_transitions
    ] == [(identity, "created"), (identity, "started"), (identity, "revised")]
    assert [call.invocation_key for call in view.tool_calls] == ["publish-1", "read-1"]
    publish, read = view.tool_calls
    assert publish.duration_ms == 0.375
    assert publish.args_excerpt == '{"work_item_id":"work:recorded"}'
    assert publish.result_excerpt == '{"ok":true}'
    assert publish.error_summary is None
    assert read.args_excerpt == "{}"
    assert read.result_excerpt == "null"
    assert read.error_summary == "read failed"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "terminal_kind", (StepTerminalKind.COMPLETED, StepTerminalKind.FAILED)
)
async def test_compression_terminal_preserves_outcome_without_work_progress(
    terminal_kind: StepTerminalKind,
) -> None:
    state = _state()
    error = (
        StepError(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary="compaction failed"),
            agent_sentence="compaction failed",
            location="compression",
        )
        if terminal_kind is StepTerminalKind.FAILED
        else None
    )
    terminal = StepTerminal(
        kind=terminal_kind,
        output=None
        if error is not None
        else StepOutput(value=python_value_ref("compression-output")),
        error=error,
        failure_origin=StepFailureOrigin.LIVE if error is not None else None,
    )
    step = state.steps[0].model_copy(
        update={
            "mode": StepMode.COMPRESSION,
            "terminal": terminal,
            "terminal_at": OccurredAt(14),
            "terminal_message_id": MessageId(f"compression:{terminal_kind.value}"),
        }
    )
    recorded = state.model_copy(update={"steps": (step,)})
    view = await _first_step_view(recorded)
    assert view.mode is StepMode.COMPRESSION
    assert view.status == terminal_kind.value
    assert view.error == (None if error is None else error.developer.summary)
    assert view.work_item_transitions == ()
    assert view.admitted_at == step.started_at
    assert view.settled_at == step.terminal_at
    detail = (
        await ContextStepQueries(
            _reads(recorded, (LogPosition(1), SchemaVersion(1), _message()))
        ).detail(_call_context(), CONTEXT_ID, RUN_ID, step.step_id)
    ).unwrap()
    assert detail.status.value == terminal_kind.value
    assert detail.mode is StepMode.COMPRESSION
    if error is None:
        assert detail.terminal_error is None
    else:
        assert detail.terminal_error is not None
        assert detail.terminal_error.summary == error.developer.summary
        assert detail.terminal_error.category == error.category.value
        assert detail.terminal_error.location == error.location


@pytest.mark.anyio
@pytest.mark.parametrize("observed", [False, True])
async def test_recording_requires_a_namespace_and_preserves_a_measured_empty_one(
    observed: bool,
) -> None:
    snapshot = _agent_prompt_snapshot().model_copy(
        update={
            "namespace_observation": AgentDataPlaneNamespaceObservation(
                functions=(), handles=(), variables=(), variable_memory_total_bytes=0
            )
            if observed
            else None
        }
    )
    if not observed:
        with pytest.raises(ValueError, match="retainable state capture"):
            derive_step_prompt_record(snapshot, step_id=StepId("step-1"))
        return
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(_recorded_prompt_operation(snapshot=snapshot),)
            )
        }
    )
    view = (
        await ContextStepQueries(
            _reads(state, (LogPosition(1), SchemaVersion(1), _message()))
        ).full_context(_call_context(), CONTEXT_ID, RUN_ID, StepId("step-1"))
    ).unwrap()
    assert view.availability is DashboardStepContextAvailability.AVAILABLE
    assert view.live_functions == ()
    assert view.live_handles == ()
    assert view.live_variables == ()
    assert view.variable_memory is not None
    assert view.variable_memory.total_bytes == 0


@pytest.mark.anyio
@pytest.mark.parametrize("completed", [False, True])
async def test_work_lifecycle_wakes_keep_the_canonical_message_identity(
    completed: bool,
) -> None:
    base = _state()
    identity = WorkItemId("work:wake")
    payload: BaseModel = (
        WorkCompleted(work_item_id=identity)
        if completed
        else WorkStarted(work_item_id=identity)
    )
    name = WORK_COMPLETED if completed else WORK_STARTED
    message = Message(
        meta=_message().meta.model_copy(
            update={"id": MessageId("work-event"), "name": name}
        ),
        data=payload,
    )
    step = base.steps[0].model_copy(
        update={
            "wake_message_ids": (message.meta.id,),
            "inbox_message_ids": (message.meta.id,),
        }
    )
    source = _reads(
        base.model_copy(update={"steps": (step,)}),
        (LogPosition(1), SchemaVersion(1), message),
    )
    view = (
        await ContextStepQueries(source).summary(
            _call_context(), CONTEXT_ID, RUN_ID, step.step_id
        )
    ).unwrap()
    assert view.wake_trigger is not None
    assert view.wake_trigger.categories == ("system",)
    assert view.wake_trigger.inputs[0].message_id == message.meta.id


@pytest.mark.anyio
async def test_failed_decision_projects_a_failed_step_without_execution() -> None:
    base = _state()
    operation = _recorded_prompt_operation(
        snapshot=_agent_prompt_snapshot(), outcome=OperationOutcome.FAILED
    )
    step = base.steps[0].model_copy(
        update={
            "terminal_message_id": MessageId("step-failed"),
            "terminal_at": OccurredAt(4),
            "terminal": StepTerminal(
                kind=StepTerminalKind.FAILED,
                output=None,
                error=StepError(
                    category=ErrorCategory.EXECUTION_FAILED,
                    developer=DeveloperDiagnostic(summary="No model is configured"),
                    agent_sentence="No model is configured",
                    location="native:model",
                ),
                failure_origin=StepFailureOrigin.LIVE,
            ),
        }
    )
    state = base.model_copy(
        update={"steps": (step,), "operations": OperationState(operations=(operation,))}
    )
    view = await _first_step_view(state)
    assert view.status == "failed"
    assert view.error == "No model is configured"
    assert view.exec_ms is None


@pytest.mark.anyio
async def test_step_detail_rejects_unknown_snapshot_fields() -> None:
    source = _reads(_state(), (LogPosition(1), SchemaVersion(1), _message()))
    detail = (
        await ContextStepQueries(source).detail(
            _call_context(), CONTEXT_ID, RUN_ID, StepId("step-1")
        )
    ).unwrap()
    payload = detail.model_dump(mode="json")
    payload["unknown_snapshot"] = []
    with pytest.raises(ValueError, match="extra_forbidden"):
        type(detail).model_validate(payload)


@pytest.mark.anyio
async def test_native_search_preserves_match_shape_plane_separation_and_plugin_sections() -> (
    None
):
    visible = AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId("input-1"),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:search"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": "hello"},
    )
    snapshot = AgentPromptSnapshot.model_validate(
        _third_party_snapshot("Work")
        .model_copy(update={"current_visible_messages": (visible,)})
        .model_dump(mode="json")
    )
    record = derive_step_prompt_record(snapshot, step_id=StepId("step-1"))
    state = _state().model_copy(
        update={"step_prompts": StepPromptState(records=(record,))}
    )

    @dataclass(frozen=True)
    class RecordedSearchReads:
        async def search_snapshot(
            self, caller: ContextCaller, context_id: ContextId
        ) -> ContextState:
            assert caller.context_id == context_id == state.record.context_id
            return state

    caller = ContextCaller(
        context_id=CONTEXT_ID, run_id=RUN_ID, operation_id=OperationId("search")
    )
    search = ContextHistorySearch(RecordedSearchReads())
    mailbox = await search.search(
        caller=caller,
        context_id=CONTEXT_ID,
        query="hello",
        plane=SearchPlane.MAILBOX,
        limit=10,
    )
    assert set(mailbox) >= {"query", "plane", "n", "steps", "items"}
    assert mailbox["plane"] == "mailbox"
    assert mailbox["n"] == 1
    assert mailbox["steps"] == [0]
    code = await search.search(
        caller=caller,
        context_id=CONTEXT_ID,
        query="Work",
        plane=SearchPlane.CODE,
        limit=10,
    )
    assert code["plane"] == "code"
    assert code["items"] == []
    assert code["n"] == 0
    assert code["steps"] == []
