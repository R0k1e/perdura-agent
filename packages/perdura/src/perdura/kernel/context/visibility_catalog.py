"""Who each canonical Context Message is for.

The fold and the wake decision read one visibility per registered Message
name: which Run inbox a fact enters, whether it wakes, and which Context input
it becomes. Nothing renders a registered Message from here; the inference
prompt is rendered from the Context snapshot.
"""

from collections.abc import Callable

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    MessagePresentationRegistration,
)
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    OwnRunAudience,
    WakeAlways,
)
from perdura.kernel.communication.message_posted_visibility import (
    MESSAGE_POSTED_VISIBILITY,
)
from perdura.kernel.context.change import CONTEXT_CHANGED, CONTEXT_CHANGED_VISIBILITY
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunSettlement,
    CodeRunStillRunning,
    InferenceContextFull,
)
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.source_failure import (
    SOURCE_FAILURE_MESSAGE_NAMES,
    SOURCE_FAILURE_VISIBILITY,
)
from perdura.kernel.context.events.visibility import (
    EVENT_FIRED_VISIBILITY,
    EVENT_TIMER_MISSED_VISIBILITY,
)
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.metadata_transform import (
    CONTEXT_METADATA_CHANGED_VISIBILITY,
)
from perdura.kernel.context.result_delivered import (
    CONTEXT_RESULT_DELIVERED,
    RESULT_DELIVERED_VISIBILITY,
)
from perdura.kernel.context.skill.commands import (
    RUN_SKILL_ACTIVATED,
    RUN_SKILL_DEACTIVATED,
)
from perdura.kernel.context.skill.presentation import SKILL_CHANGE_VISIBILITY
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_FAILED,
    DELIVERY_SUCCEEDED,
)
from perdura.kernel.delivery.transform import (
    DELIVERY_ABANDONED_VISIBILITY,
    DELIVERY_FAILED_VISIBILITY,
    DELIVERY_SUCCEEDED_VISIBILITY,
)
from perdura.kernel.execution.message_visibility import (
    RUN_COMPRESSION_REQUEST_VISIBILITY,
    RUN_MAINTENANCE_REQUEST_VISIBILITY,
    STEP_CHECK_RECEIPT_VISIBILITY,
    STEP_WRITE_RECEIPT_VISIBILITY,
)
from perdura.kernel.execution.observation_show_transform import (
    OBSERVATION_SHOWN,
    OBSERVATION_SHOWN_VISIBILITY,
)
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    RUN_OPENING_BRIEF_VISIBILITY,
)
from perdura.kernel.execution.step_check_receipt import STEP_CHECK_RECEIPT
from perdura.kernel.execution.step_report import STEP_REPORT, STEP_REPORT_VISIBILITY
from perdura.kernel.execution.step_write_receipt import STEP_WRITE_RECEIPT
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.special_requests import (
    RUN_COMPRESSION_REQUESTED,
    RUN_MAINTENANCE_REQUESTED,
)

HANDLE_READY_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="owner_run_id"), wake=WakeAlways()
)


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


def _admits_full_inference(message: Message, context: MessageVisibilityContext) -> bool:
    return (
        isinstance(message.data, InferenceContextFull)
        and message.data.context_id == context.context_id
    )


def _own_context_input(
    predicate: Callable[[Message, MessageVisibilityContext], bool], rule: str
) -> MessageVisibility:
    return MessageVisibility(
        audience=ContextBroadcastAudience(),
        admit=MessageVisibilityCondition(predicate=predicate, rule=rule),
        wake=WakeAlways(),
    )


_CORE_VISIBILITY: tuple[tuple[str, tuple[MessageName, ...], MessageVisibility], ...] = (
    ("core.communication", (MESSAGE_POSTED,), MESSAGE_POSTED_VISIBILITY),
    ("core.delivery", (DELIVERY_FAILED,), DELIVERY_FAILED_VISIBILITY),
    ("core.delivery", (DELIVERY_ABANDONED,), DELIVERY_ABANDONED_VISIBILITY),
    ("core.delivery", (DELIVERY_SUCCEEDED,), DELIVERY_SUCCEEDED_VISIBILITY),
    ("core.context-change", (CONTEXT_CHANGED,), CONTEXT_CHANGED_VISIBILITY),
    (
        "core.context-metadata",
        (CONTEXT_METADATA_CHANGED,),
        CONTEXT_METADATA_CHANGED_VISIBILITY,
    ),
    (
        "core.skill",
        (RUN_SKILL_ACTIVATED, RUN_SKILL_DEACTIVATED),
        SKILL_CHANGE_VISIBILITY,
    ),
    ("core.event-fired", (EVENT_FIRED,), EVENT_FIRED_VISIBILITY),
    ("core.event-fired", (EVENT_TIMER_MISSED,), EVENT_TIMER_MISSED_VISIBILITY),
    (
        "core.code-run",
        (CODE_RUN_SETTLED,),
        _own_context_input(
            _admits_code_outcome,
            "A CodeRun settlement the wake table marks as an Inbox input goes "
            "to its owning Context.",
        ),
    ),
    (
        "core.code-run",
        (CODE_RUN_STILL_RUNNING,),
        _own_context_input(
            _admits_code_reminder,
            "A reminder that a CodeRun is still running goes to its owning Context.",
        ),
    ),
    (
        "core.code-run",
        (INFERENCE_CONTEXT_FULL,),
        _own_context_input(
            _admits_full_inference,
            "An inference that ended with its context full goes to its owning Context.",
        ),
    ),
    ("core.event-source", SOURCE_FAILURE_MESSAGE_NAMES, SOURCE_FAILURE_VISIBILITY),
    ("core.handle", (HANDLE_READY,), HANDLE_READY_VISIBILITY),
    (
        "core.context-result",
        (CONTEXT_RESULT_DELIVERED,),
        RESULT_DELIVERED_VISIBILITY,
    ),
    # Step-era facts: a Step report, write or check receipt and opening brief
    # belong to a Step exit or a Run admission. Their visibility decides which
    # Run inbox each enters when an old Context log is folded.
    ("core.run", (STEP_WRITE_RECEIPT,), STEP_WRITE_RECEIPT_VISIBILITY),
    ("core.run", (STEP_CHECK_RECEIPT,), STEP_CHECK_RECEIPT_VISIBILITY),
    ("core.run", (STEP_REPORT,), STEP_REPORT_VISIBILITY),
    ("core.run", (RUN_OPENING_BRIEF,), RUN_OPENING_BRIEF_VISIBILITY),
    ("core.run", (OBSERVATION_SHOWN,), OBSERVATION_SHOWN_VISIBILITY),
    (
        "core.run",
        (RUN_COMPRESSION_REQUESTED,),
        RUN_COMPRESSION_REQUEST_VISIBILITY,
    ),
    (
        "core.run",
        (RUN_MAINTENANCE_REQUESTED,),
        RUN_MAINTENANCE_REQUEST_VISIBILITY,
    ),
)


def install_context_message_visibility(
    *,
    registry: MessageDefinitionRegistry,
    additional_registrations: tuple[MessagePresentationRegistration, ...],
) -> None:
    """Register every core Context Message's visibility, then each Plugin's."""

    for registration in additional_registrations:
        registry.register_visibility(
            registration.target,
            owner=f"plugin-package:{registration.target}",
            visibility=registration.visibility,
        )
    for owner, names, visibility in _CORE_VISIBILITY:
        for name in names:
            registry.register_visibility(name, owner=owner, visibility=visibility)


__all__ = ["HANDLE_READY_VISIBILITY", "install_context_message_visibility"]
