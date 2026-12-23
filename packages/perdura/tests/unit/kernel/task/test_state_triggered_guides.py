"""Current Run and Context Work facts drive state-specific guide contributors."""

from __future__ import annotations

import pytest
from helpers.builtin_plugins import register_standard_plugins
from helpers.compound_context_facts import observations
from helpers.context_definitions import historical_context_commands as context_commands
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.python_values import python_value_ref
from helpers.runtime_context import runtime_context
from perdura.abi.execution.file_write_capture import (
    FILE_WRITE_OP_OPEN_WRITE,
    CapturedFileWrite,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
    WorkItemGoalBinding,
)
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    InteractionResponseContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.config import ExecutionConfig
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.context.work.tool_guide import (
    requester_instruction_guide,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.kernel.execution.step_report_transform import (
    step_report_guide,
)
from perdura.kernel.execution.step_write_receipt import (
    STEP_WRITE_RECEIPT,
    StepWriteReceipt,
    WriteReceiptContent,
    WriteReceiptCounts,
    WriteReceiptEntry,
    WriteReceiptEntryKind,
    WriteReceiptKindCounts,
    WriteReceiptObservationSource,
    WriteReceiptProjection,
    WriteReceiptSample,
)
from perdura.kernel.execution.step_write_receipt_transform import (
    step_write_receipt_guide,
)
from perdura.kernel.run.commands import RecordStepExit, RunContinue
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
    WorkItemId,
)

_CONTEXT = ContextId("context-guided")
_RUN = RunId("run-guided")
_STEP = StepId("step-guided")
_OPERATOR = dashboard_endpoint_id("context-guided")
_PARENT = context_endpoint_id("context-parent")
_SIBLING = context_endpoint_id("context-sibling")
_RUNTIME_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:context:run"),
)
_WORKDIR = "/contexts/long-context/runs/run-0/workdir"


@pytest.fixture(scope="module")
def tool_docs() -> ToolDocsSnapshot:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry.build_tool_docs_snapshot()


def _runtime_message(message_id: str, name, data) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=_RUNTIME_SOURCE,
            at=OccurredAt(1.0),
        ),
        data=data,
    )


def _receipt_message(
    *,
    sample: WriteReceiptSample,
) -> Message:
    entry = WriteReceiptEntry(
        path="digest.md",
        kind=WriteReceiptEntryKind.TEXT,
        observed_by=WriteReceiptObservationSource.CAPTURE,
    )
    receipt = WriteReceiptProjection(
        counts=WriteReceiptCounts(
            changed_total=1,
            by_kind=WriteReceiptKindCounts(text=1),
        ),
        changed=(entry,),
        content=(WriteReceiptContent(path="digest.md", sample=sample),),
    )
    return _runtime_message(
        "write-receipt",
        STEP_WRITE_RECEIPT,
        StepWriteReceipt(
            context_id=_CONTEXT,
            run_id=_RUN,
            step_id=_STEP,
            receipt=receipt,
        ),
    )


def _work_item(
    work_item_id: str,
    *,
    goal: str,
    done_when: str,
    phase: WorkPhase,
) -> WorkItemRecord:
    return WorkItemRecord(
        work_item_id=WorkItemId(work_item_id),
        context_id=LONG_CONTEXT_ID,
        goal=goal,
        done_when=(done_when,),
        phase=phase,
    )


def _write_receipt_exit(work_items: tuple[WorkItemRecord, ...]) -> Message:
    run_id = RunId("run-0")
    step_id = StepId("run-0:step-0")
    output = StepOutput(value=python_value_ref("step-output"))
    state = long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state
    state = ContextState.model_validate(
        {**state.model_dump(mode="python"), "work": WorkState(items=work_items)}
    )
    command = RecordStepExit(
        context_id=LONG_CONTEXT_ID,
        run_id=run_id,
        step_id=step_id,
        attempt=AttemptOrdinal(1),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED,
            output=output,
            error=None,
        ),
        execution=StepExecutionRecord(
            execution_ms=0.0,
            canonical_code="pass",
            runtime_context=runtime_context(
                context_id=LONG_CONTEXT_ID,
                run_id=run_id,
                step_id=step_id,
            ),
            execution_result=output,
            text_output="",
        ),
        transition=RunContinue(),
        message_id=MessageId("step-completed"),
        occurred_at=OccurredAt(9001),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("test:receipt-guide"),
        ),
        captured_file_writes=(
            CapturedFileWrite(
                operation_id=OperationId("write-digest"),
                op_name=FILE_WRITE_OP_OPEN_WRITE,
                path=f"{_WORKDIR}/digest.md",
                before_status=WriteContentCaptureStatus.ABSENT,
                before_text=None,
                after_status=WriteContentCaptureStatus.CAPTURED,
                after_text="\n".join(f"line-{index}" for index in range(200)),
            ),
        ),
        workdir_delta=WorkdirSnapshotDelta(root=_WORKDIR, available=True),
    )
    definition = next(
        item
        for item in context_commands(
            ExecutionConfig(runtime_operation_timeout_seconds=5)
        )
        if str(item.name) == "run.record_step_exit"
    )
    return next(
        message
        for message in observations(definition.decision(command, state))
        if message.meta.name == STEP_WRITE_RECEIPT
    )


def _report_message(
    *,
    unshown_structured_inputs: tuple[str, ...] = (),
    unread_at_park: int = 0,
) -> Message:
    return _runtime_message(
        "step-report",
        STEP_REPORT,
        StepReport(
            context_id=_CONTEXT,
            run_id=_RUN,
            step_id=_STEP,
            index=StepSeq(0),
            mode=StepMode.NORMAL,
            outcome=StepReportOutcome.COMPLETED,
            unshown_structured_inputs=unshown_structured_inputs,
            unread_at_park=unread_at_park,
        ),
    )


def test_a_partial_write_receipt_guides_show_and_names_a_checkable_work_goal(
    tool_docs: ToolDocsSnapshot,
) -> None:
    receipt = _write_receipt_exit(
        (
            _work_item(
                "matching-active",
                goal="Write the digest",
                done_when="digest.md contains the word digest",
                phase=WorkPhase.ACTIVE,
            ),
            _work_item(
                "unmatched-active",
                goal="Summarize the project",
                done_when="the project summary is concise",
                phase=WorkPhase.ACTIVE,
            ),
            _work_item(
                "matching-ready",
                goal="Prepare a second digest",
                done_when="digest.md is complete",
                phase=WorkPhase.READY,
            ),
            _work_item(
                "matching-completed",
                goal="Archive the digest",
                done_when="digest.md is archived",
                phase=WorkPhase.COMPLETED,
            ),
        )
    )
    payload = receipt.data
    assert isinstance(payload, StepWriteReceipt)
    assert tuple(item.goal for item in payload.checkable_work_items) == (
        "Write the digest",
    )

    guides = step_write_receipt_guide(
        receipt, AgentViewContext(tool_docs_snapshot=tool_docs)
    )

    assert len(guides) == 2


def test_a_complete_write_sample_needs_no_show_guide(
    tool_docs: ToolDocsSnapshot,
) -> None:
    receipt = _receipt_message(
        sample=WriteReceiptSample(head=("digest",), lines_total=1)
    )

    assert (
        step_write_receipt_guide(
            receipt, AgentViewContext(tool_docs_snapshot=tool_docs)
        )
        == ()
    )


def test_a_partial_write_without_a_checkable_work_fact_offers_only_show(
    tool_docs: ToolDocsSnapshot,
) -> None:
    receipt = _receipt_message(
        sample=WriteReceiptSample(head=("line-0",), lines_total=200)
    )

    guides = step_write_receipt_guide(
        receipt, AgentViewContext(tool_docs_snapshot=tool_docs)
    )

    assert len(guides) == 1


def test_a_park_report_names_unread_mail_and_the_declared_waker(
    tool_docs: ToolDocsSnapshot,
) -> None:
    context = AgentViewContext(tool_docs_snapshot=tool_docs)

    (guide,) = step_report_guide(_report_message(unread_at_park=2), context)

    assert step_report_guide(_report_message(), context) == ()


def test_a_silent_report_adds_no_state_triggered_guide(
    tool_docs: ToolDocsSnapshot,
) -> None:
    assert (
        step_report_guide(
            _report_message(), AgentViewContext(tool_docs_snapshot=tool_docs)
        )
        == ()
    )


def _binding(*, context_id: ContextId, is_open: bool) -> WorkItemGoalBinding:
    return WorkItemGoalBinding(
        work_item_id=f"work-{context_id}-{is_open}",
        goal="Extract the titles",
        context_id=str(context_id),
        is_open=is_open,
    )


def _posted(message_id: str, *, sender: EndpointId, content=None) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=sender,
            ),
            at=OccurredAt(5.0),
        ),
        data=MessagePosted(
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=sender,
            content=content
            or TextMessageContent(
                kind=MessageContentKind.TEXT,
                text="Also include the authors.",
            ),
            attachments=(),
            origin=None,
        ),
    )


def _requester_context(
    *bindings: WorkItemGoalBinding,
    requester_endpoint: EndpointId | None = None,
) -> AgentViewContext:
    return AgentViewContext(
        viewer_endpoint_id=context_endpoint_id(str(_CONTEXT)),
        requester_endpoint_id=requester_endpoint,
        endpoint_authorities=(
            EndpointAuthorityBinding(
                endpoint_id=_OPERATOR, authority=MessageAuthority.USER
            ),
            EndpointAuthorityBinding(
                endpoint_id=_PARENT,
                authority=MessageAuthority.AGENT,
                context_id=ContextId("context-parent"),
            ),
            EndpointAuthorityBinding(
                endpoint_id=_SIBLING,
                authority=MessageAuthority.AGENT,
                context_id=ContextId("context-sibling"),
            ),
        ),
        work_item_goals=bindings,
    )


def test_a_requester_message_names_the_current_contexts_open_work() -> None:
    open_work = _binding(context_id=_CONTEXT, is_open=True)

    (guide,) = requester_instruction_guide(
        _posted("operator-message", sender=_OPERATOR),
        _requester_context(open_work),
    )

    assert open_work.goal in guide


def test_a_parent_context_message_is_agent_data() -> None:
    open_work = _binding(context_id=_CONTEXT, is_open=True)

    assert (
        requester_instruction_guide(
            _posted("parent-message", sender=_PARENT),
            _requester_context(open_work, requester_endpoint=_PARENT),
        )
        == ()
    )


def test_requester_guide_requires_open_work_owned_by_the_viewing_context() -> None:
    closed = _requester_context(_binding(context_id=_CONTEXT, is_open=False))
    other_context_work = _requester_context(
        _binding(context_id=ContextId("context-other"), is_open=True)
    )
    another_requester = _requester_context(
        _binding(context_id=_CONTEXT, is_open=True),
        requester_endpoint=_PARENT,
    )

    assert (
        requester_instruction_guide(_posted("closed", sender=_OPERATOR), closed) == ()
    )
    assert (
        requester_instruction_guide(
            _posted("other-context", sender=_OPERATOR), other_context_work
        )
        == ()
    )
    assert (
        requester_instruction_guide(
            _posted("non-requester", sender=_SIBLING), another_requester
        )
        == ()
    )


def test_an_interaction_response_from_the_requester_is_not_a_new_instruction() -> None:
    open_work = _binding(context_id=_CONTEXT, is_open=True)
    response = InteractionResponseContent(
        kind=MessageContentKind.INTERACTION_RESPONSE,
        response=ConfirmationResponse(
            intent=InteractionIntent.CONFIRMATION,
            confirmed=True,
        ),
    )

    assert (
        requester_instruction_guide(
            _posted("operator-response", sender=_OPERATOR, content=response),
            _requester_context(open_work),
        )
        == ()
    )
