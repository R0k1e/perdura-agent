"""The canonical Context Message presentation pipeline."""

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
    MessagePresentation,
    MessagePresentationRegistration,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    OwnRunAudience,
    WakeAlways,
)
from perdura.abi.plugin.tool_result import (
    build_plugin_tool_result_permission_denial_guide_contribution,
)
from perdura.kernel.communication.message_posted_visibility import (
    MESSAGE_POSTED_VISIBILITY,
)
from perdura.kernel.communication.transform import (
    CommunicationMessagePresentation,
    communication_message_guide,
)
from perdura.kernel.context.change import CONTEXT_CHANGED, CONTEXT_CHANGED_VISIBILITY
from perdura.kernel.context.change_transform import ContextChangedPresentation
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeDecisionRequest,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunStillRunning,
    CodeRunStopPoint,
    InferenceContextFull,
)
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.source_failure import (
    SOURCE_FAILURE_MESSAGE_NAMES,
    SOURCE_FAILURE_VISIBILITY,
    SourceFailurePresentation,
)
from perdura.kernel.context.events.tool_guide import (
    EVENTS_TOOL_RESULT,
    events_subscribe_result_guide,
)
from perdura.kernel.context.events.visibility import (
    EVENT_FIRED_VISIBILITY,
    EVENT_TIMER_MISSED_VISIBILITY,
    EventFiredNoticePresentation,
    EventTimerMissedPresentation,
)
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.metadata_transform import (
    CONTEXT_METADATA_CHANGED_VISIBILITY,
    InstructionsRevisedPresentation,
)
from perdura.kernel.context.result_delivered import (
    CONTEXT_RESULT_DELIVERED,
    RESULT_DELIVERED_VISIBILITY,
    ResultDeliveredPresentation,
    result_delivered_guide,
)
from perdura.kernel.context.skill.commands import (
    RUN_SKILL_ACTIVATED,
    RUN_SKILL_DEACTIVATED,
)
from perdura.kernel.context.skill.presentation import (
    SKILL_CHANGE_VISIBILITY,
    skill_change_presentation,
)
from perdura.kernel.context.work.tool_guide import (
    WORK_TOOL_RESULT,
    requester_instruction_guide,
    work_tool_result_guide,
)
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_FAILED,
    DELIVERY_SUCCEEDED,
)
from perdura.kernel.delivery.transform import (
    DELIVERY_ABANDONED_VISIBILITY,
    DELIVERY_FAILED_VISIBILITY,
    DELIVERY_SUCCEEDED_VISIBILITY,
    project_delivery_failure,
    project_delivery_success,
)
from perdura.kernel.execution.message_visibility import (
    STEP_CHECK_RECEIPT_VISIBILITY,
    STEP_WRITE_RECEIPT_VISIBILITY,
)
from perdura.kernel.execution.observation_show_transform import (
    OBSERVATION_SHOWN,
    OBSERVATION_SHOWN_VISIBILITY,
    observation_shown_guide,
    observation_shown_presentation,
)
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    RUN_OPENING_BRIEF_VISIBILITY,
    RunOpeningBriefPresentation,
)
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.execution.step_check_receipt_transform import (
    StepCheckReceiptPresentation,
)
from perdura.kernel.execution.step_report import STEP_REPORT, STEP_REPORT_VISIBILITY
from perdura.kernel.execution.step_report_transform import StepReportPresentation
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.execution.step_write_receipt_transform import (
    StepWriteReceiptPresentation,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HandleReadyPresentation,
    handle_ready_guide,
)
from perdura.kernel.run.special_request_transform import (
    install_special_run_presentations,
)
from pydantic import BaseModel, ConfigDict, Field


def _admits_code_outcome(message: Message, context: MessageVisibilityContext) -> bool:
    return (
        isinstance(message.data, CodeRunSettlement)
        and message.data.claim.context_id == context.context_id
        and message.data.wakes
    )


def _admits_code_reminder(message: Message, context: MessageVisibilityContext) -> bool:
    return (
        isinstance(message.data, CodeRunStillRunning)
        and message.data.context_id == context.context_id
    )


class CodeReminderProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: str
    title: str | None
    still_running_after_seconds: float
    reminder: int
    stopped_at: CodeRunStopPoint | None
    # Said only when this CodeRun's synchronous code holds the event loop.
    blocked_event_loop: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


def _blocked_loop_note(reminder: CodeRunStillRunning) -> str | None:
    if reminder.blocked_loop_seconds is None:
        return None
    return (
        f"Synchronous code in this CodeRun has held the event loop for "
        f"{round(reminder.blocked_loop_seconds)}s at stopped_at; every other "
        "CodeRun and Handle of this Agent waits until it yields. Run blocking "
        "work with `await asyncio.to_thread(...)`, or cancel this CodeRun by "
        "naming its id in a code call's `cancel`."
    )


def _project_code_reminder(
    message: Message, context: AgentViewContext
) -> AgentVisibleMessageProjection:
    del context
    if not isinstance(message.data, CodeRunStillRunning):
        raise ValueError("Expected a CodeRun progress reminder")
    return AgentVisibleMessageProjection(
        data=normalize_agent_visible_data(
            CodeReminderProjection(
                code_run_id=str(message.data.code_run_id),
                title=message.data.title,
                still_running_after_seconds=round(message.data.elapsed_seconds),
                reminder=message.data.ordinal,
                stopped_at=message.data.stopped_at,
                blocked_event_loop=_blocked_loop_note(message.data),
            ).model_dump(mode="json")
        )
    )


def _admits_full_inference(message: Message, context: MessageVisibilityContext) -> bool:
    return (
        isinstance(message.data, InferenceContextFull)
        and message.data.context_id == context.context_id
    )


class FullInferenceProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input_message_id: str
    reason: str


def _project_full_inference(
    message: Message, context: AgentViewContext
) -> AgentVisibleMessageProjection:
    del context
    if not isinstance(message.data, InferenceContextFull):
        raise ValueError("Expected an inference that ran full")
    return AgentVisibleMessageProjection(
        data=normalize_agent_visible_data(
            FullInferenceProjection(
                input_message_id=str(message.data.input_message_id),
                reason=message.data.reason,
            ).model_dump(mode="json")
        )
    )


class CodeOutcomeProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: CodeRunOutcome
    detail: str
    decision: CodeDecisionRequest | None
    value_excerpt: str | None
    stdout_tail: str
    stderr_tail: str
    traceback: str | None


def _project_code_outcome(
    message: Message, context: AgentViewContext
) -> AgentVisibleMessageProjection:
    del context
    if not isinstance(message.data, CodeRunSettlement):
        raise ValueError("Expected a CodeRun settlement")
    return AgentVisibleMessageProjection(
        data=normalize_agent_visible_data(
            CodeOutcomeProjection(
                outcome=message.data.outcome,
                detail=message.data.detail,
                decision=message.data.decision,
                value_excerpt=message.data.value_excerpt,
                stdout_tail=message.data.stdout_tail,
                stderr_tail=message.data.stderr_tail,
                traceback=message.data.traceback,
            )
        ),
    )


def install_context_message_presentations(
    *,
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
    additional_presentations: tuple[MessagePresentationRegistration, ...],
) -> None:
    for registration in additional_presentations:
        registry.register_presentation(
            registration.target,
            registration.presentation,
            owner=f"plugin-package:{registration.target}",
            visibility=registration.visibility,
        )
    _install_permission_denial_guides(guide_registry, additional_presentations)
    _install_communication_presentation(registry, guide_registry)
    _install_delivery_presentation(registry)
    _install_work_tool_result_guide(guide_registry)
    _install_events_subscribe_result_guide(guide_registry)
    _install_context_change_presentation(registry)
    _install_instructions_revised_presentation(registry)
    _install_skill_change_presentation(registry)
    _install_event_fired_presentation(registry)
    registry.register_presentation(
        CODE_RUN_SETTLED,
        MessagePresentation(projector=_project_code_outcome),
        owner="core.code-run",
        visibility=MessageVisibility(
            audience=ContextBroadcastAudience(),
            admit=MessageVisibilityCondition(
                predicate=_admits_code_outcome,
                rule="A CodeRun settlement the wake table marks as an Inbox input goes to its owning Context.",
            ),
            wake=WakeAlways(),
        ),
    )
    registry.register_presentation(
        CODE_RUN_STILL_RUNNING,
        MessagePresentation(projector=_project_code_reminder),
        owner="core.code-run",
        visibility=MessageVisibility(
            audience=ContextBroadcastAudience(),
            admit=MessageVisibilityCondition(
                predicate=_admits_code_reminder,
                rule="A reminder that a CodeRun is still running goes to its owning Context.",
            ),
            wake=WakeAlways(),
        ),
    )
    registry.register_presentation(
        INFERENCE_CONTEXT_FULL,
        MessagePresentation(projector=_project_full_inference),
        owner="core.code-run",
        visibility=MessageVisibility(
            audience=ContextBroadcastAudience(),
            admit=MessageVisibilityCondition(
                predicate=_admits_full_inference,
                rule="An inference that ended with its context full goes to its owning Context.",
            ),
            wake=WakeAlways(),
        ),
    )
    _install_source_failure_presentation(registry)
    _install_handle_ready_presentation(registry, guide_registry)
    _install_result_delivered_presentation(registry, guide_registry)
    _install_recorded_step_presentations(registry)
    _install_observation_shown_presentation(registry, guide_registry)
    install_special_run_presentations(registry, guide_registry)


def _install_observation_shown_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    guide_registry.register(
        MessageGuideContribution(
            target=OBSERVATION_SHOWN,
            contributor_id="truncated-value-show",
            contributor=observation_shown_guide,
            injection_rule="A truncated value show explains its page and continuation.",
        ),
        owner="core.run",
    )
    registry.register_presentation(
        OBSERVATION_SHOWN,
        observation_shown_presentation(),
        owner="core.run",
        visibility=OBSERVATION_SHOWN_VISIBILITY,
    )


def _install_recorded_step_presentations(registry: MessageDefinitionRegistry) -> None:
    """Keep Step-era facts folding into the Run inbox they entered.

    A Step report, write or check receipt and opening brief belong to a Step
    exit or a Run admission. Their visibility decides which Run inbox each
    enters when the Context state is folded, so each keeps its registration.
    No prompt resolves a guide for them, so none is registered.
    """

    for name, presentation, visibility in (
        (
            STEP_WRITE_RECEIPT,
            StepWriteReceiptPresentation(),
            STEP_WRITE_RECEIPT_VISIBILITY,
        ),
        (
            STEP_CHECK_RECEIPT,
            StepCheckReceiptPresentation(),
            STEP_CHECK_RECEIPT_VISIBILITY,
        ),
        (STEP_REPORT, StepReportPresentation(), STEP_REPORT_VISIBILITY),
        (
            RUN_OPENING_BRIEF,
            RunOpeningBriefPresentation(),
            RUN_OPENING_BRIEF_VISIBILITY,
        ),
    ):
        registry.register_presentation(
            name,
            MessagePresentation(projector=presentation),
            owner="core.run",
            visibility=visibility,
        )


def _install_permission_denial_guides(
    guide_registry: MessageGuideContributionRegistry,
    additional_presentations: tuple[MessagePresentationRegistration, ...],
) -> None:
    """Give every Plugin tool-result fact the one permission-denial guide.

    A Plugin acquires this guide by emitting a tool result at all: the target
    set is read off the tool-result presentations this install already
    receives, each carrying its own Plugin name, rather than authored per
    Plugin or kept as a second list of Plugin names. The contribution is
    core-owned because the refusal it answers is the runtime's, not the
    Plugin's.

    The target stays `plugin.<name>.tool_result` even though that Message now
    reaches no mailbox: the Agent reads a tool outcome as a row of its Step's
    own `step.report`, and `StepReportGuide` re-dispatches each row through
    exactly this target.
    """

    for registration in additional_presentations:
        plugin = registration.tool_result_plugin
        if plugin is None:
            continue
        guide_registry.register(
            build_plugin_tool_result_permission_denial_guide_contribution(plugin),
            owner="core.permission",
        )


def _install_communication_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    communication = CommunicationMessagePresentation()
    registry.register_presentation(
        MESSAGE_POSTED,
        MessagePresentation(projector=communication),
        owner="core.communication",
        visibility=MESSAGE_POSTED_VISIBILITY,
    )
    guide_registry.register(
        MessageGuideContribution(
            target=MESSAGE_POSTED,
            contributor_id="channel-route",
            contributor=communication_message_guide,
            injection_rule=(
                "Runs when a message.posted Message is projected to the Agent. "
                "Adds how to reply on the originating channel. When the sender "
                "is another Context, says what it is to the reader -- its parent, "
                "or a Context whose AgentHandle carries the header's sender -- and "
                "that its message is agent data. Adds nothing when the sender "
                "endpoint is the viewing Task's own: its receipt carries no "
                "guide."
            ),
        ),
        owner="core.communication",
    )


def _install_delivery_presentation(
    registry: MessageDefinitionRegistry,
) -> None:
    presentation = MessagePresentation(projector=project_delivery_failure)
    visibility_by_target = (
        (DELIVERY_FAILED, DELIVERY_FAILED_VISIBILITY),
        (DELIVERY_ABANDONED, DELIVERY_ABANDONED_VISIBILITY),
    )
    for target, visibility in visibility_by_target:
        registry.register_presentation(
            target,
            presentation,
            owner="core.delivery",
            visibility=visibility,
        )
    registry.register_presentation(
        DELIVERY_SUCCEEDED,
        MessagePresentation(projector=project_delivery_success),
        owner="core.delivery",
        visibility=DELIVERY_SUCCEEDED_VISIBILITY,
    )


def _install_work_tool_result_guide(
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    guide_registry.register(
        MessageGuideContribution(
            target=MESSAGE_POSTED,
            contributor_id="requester-instruction-reconcile",
            contributor=requester_instruction_guide,
            injection_rule=(
                "Runs for a communication.message_posted fact with USER "
                "authority. When the viewing Task holds open WorkItems, names "
                "their goals and the reconciliation owed before acting on the "
                "new message. A parent Task's message is agent data and owes "
                "none."
            ),
        ),
        owner="core.work",
    )
    guide_registry.register(
        MessageGuideContribution(
            target=WORK_TOOL_RESULT,
            contributor_id="work-transition-next-call",
            contributor=work_tool_result_guide,
            injection_rule=(
                "Runs for a plugin.tool-task.tool_result fact, the calling "
                "Task's own mailbox item for one Work tool outcome. Adds the "
                "WorkItem transition(s) a refusal already determines: every "
                "currently legal trigger (GUIDE-CANDIDATES-001) when a "
                "transition was refused with work_transition_invalid."
            ),
        ),
        owner="core.work",
    )


def _install_events_subscribe_result_guide(
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    """FLOW-CHAIN-002 (ACTION mode, second point): a successful
    events.subscribe result guides to the returned Handle's own methods."""

    guide_registry.register(
        MessageGuideContribution(
            target=EVENTS_TOOL_RESULT,
            contributor_id="events-subscribe-next-call",
            contributor=events_subscribe_result_guide,
            injection_rule=(
                "Runs for a plugin.tool-events.tool_result fact, which the "
                "Agent reads as one row of its Step's own step.report. Adds "
                "the EventSubscriptionHandle method the returned subscription "
                "now supports, when the current fact is a successful "
                "events.subscribe result."
            ),
        ),
        owner="core.events",
    )


HANDLE_READY_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="owner_run_id"), wake=WakeAlways()
)


def _install_handle_ready_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    handle_ready = HandleReadyPresentation()
    registry.register_presentation(
        HANDLE_READY,
        MessagePresentation(projector=handle_ready),
        owner="core.handle",
        visibility=HANDLE_READY_VISIBILITY,
    )
    guide_registry.register(
        MessageGuideContribution(
            target=HANDLE_READY,
            contributor_id="terminal-read",
            contributor=handle_ready_guide,
            injection_rule=(
                "Runs when a handle.ready Message is projected to the Agent. "
                "A succeeded Handle is read by awaiting it; a failed, "
                "timed-out or outcome-unknown Handle is recovered with "
                "history() when that method exists, otherwise the guide names "
                "the typed exception awaiting it would raise. A "
                "cancelled Handle yields nothing."
            ),
        ),
        owner="core.handle",
    )


def _install_result_delivered_presentation(
    registry: MessageDefinitionRegistry,
    guide_registry: MessageGuideContributionRegistry,
) -> None:
    """Name a result a workspace delivered to the Personal execution that opened it."""

    registry.register_presentation(
        CONTEXT_RESULT_DELIVERED,
        MessagePresentation(projector=ResultDeliveredPresentation()),
        owner="core.context-result",
        visibility=RESULT_DELIVERED_VISIBILITY,
    )
    guide_registry.register(
        MessageGuideContribution(
            target=CONTEXT_RESULT_DELIVERED,
            contributor_id="delivered-file-fetch",
            contributor=result_delivered_guide,
            injection_rule=(
                "Runs when a context.result_delivered Message is projected to "
                "Personal. When the workspace's AgentHandle is bound, names "
                "fetch(), which copies a delivered file; adds nothing otherwise."
            ),
        ),
        owner="core.context-result",
    )


def _install_context_change_presentation(
    registry: MessageDefinitionRegistry,
) -> None:
    """The one mailbox item a Job-scope change produces."""

    registry.register_presentation(
        CONTEXT_CHANGED,
        MessagePresentation(projector=ContextChangedPresentation()),
        owner="core.context-change",
        visibility=CONTEXT_CHANGED_VISIBILITY,
    )


def _install_skill_change_presentation(registry: MessageDefinitionRegistry) -> None:
    """Tell a Task its Skill set changed, and wake it when it parked on that."""

    for name in (RUN_SKILL_ACTIVATED, RUN_SKILL_DEACTIVATED):
        registry.register_presentation(
            name,
            skill_change_presentation(),
            owner="core.skill",
            visibility=SKILL_CHANGE_VISIBILITY,
        )


def _install_instructions_revised_presentation(
    registry: MessageDefinitionRegistry,
) -> None:
    """Wake the Agent once when its creator revises the Context instructions."""

    registry.register_presentation(
        CONTEXT_METADATA_CHANGED,
        MessagePresentation(projector=InstructionsRevisedPresentation()),
        owner="core.context-metadata",
        visibility=CONTEXT_METADATA_CHANGED_VISIBILITY,
    )


def _install_source_failure_presentation(registry: MessageDefinitionRegistry) -> None:
    """State a refused source item, and a source unavailable or restored, to its Context."""

    for name in SOURCE_FAILURE_MESSAGE_NAMES:
        registry.register_presentation(
            name,
            MessagePresentation(projector=SourceFailurePresentation()),
            owner="core.event-source",
            visibility=SOURCE_FAILURE_VISIBILITY,
        )


def _install_event_fired_presentation(registry: MessageDefinitionRegistry) -> None:
    """Deliver event.fired as ordinary input to its subscription's Context."""

    registry.register_presentation(
        EVENT_FIRED,
        MessagePresentation(projector=EventFiredNoticePresentation()),
        owner="core.event-fired",
        visibility=EVENT_FIRED_VISIBILITY,
    )
    registry.register_presentation(
        EVENT_TIMER_MISSED,
        MessagePresentation(projector=EventTimerMissedPresentation()),
        owner="core.event-fired",
        visibility=EVENT_TIMER_MISSED_VISIBILITY,
    )
