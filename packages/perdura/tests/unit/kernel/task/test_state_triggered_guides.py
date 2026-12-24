"""Current Run and Context Work facts drive state-specific guide contributors."""

from __future__ import annotations

from perdura.abi.execution.step_mode import StepMode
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
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.execution.step_report import (
    STEP_REPORT,
    StepReport,
    StepReportOutcome,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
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
