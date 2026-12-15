"""Project canonical messages into inbox delivery facts.

Eligibility is one generic function over the visibility declaration each
presentation was registered with, not a switchboard this module maintains.
The only Message names left here
belong to Step-input reservation, which asks when a delivery is reserved and
settled rather than who receives it.
"""

from __future__ import annotations

from typing import Protocol, assert_never

from perdura.abi.execution.syscall import (
    OperationState,
    StepOperationOrigin,
)
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import (
    ChannelMemberAudience,
    ContextBroadcastAudience,
    DeliveryOriginRunAudience,
    MessageAudience,
    MessageVisibilityContext,
    NoRunAudience,
    OperationOriginRunAudience,
    OwnerContextAudience,
    OwnRunAudience,
    declared_payload_fields,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    CONTEXT_CHANGED_SCHEMA_VERSION,
    ContextChanged,
    WorkChangeLine,
    WorkChangeTransition,
    line_is_a_wait_outcome,
)
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_DECODABLE_VERSIONS,
    decode_handle_ready,
    restates_a_settlement,
)
from perdura.kernel.operation.result_read import operation_result_was_read
from perdura.kernel.run.delivered_result import (
    interaction_answer_reads,
    interaction_answer_was_read,
    is_plugin_tool_result,
    read_was_already_delivered,
)
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.inbox_step_input import (
    TERMINAL_STEP_MESSAGES,
    reserve_step_input,
    settle_step_input,
)
from perdura.kernel.run.messages import STEP_STARTED, StepStarted
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.wait_message_view import run_wait_message_view
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    DeliveryId,
    LogPosition,
    MessageId,
    OperationId,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel


class DeliverableInboxState(Protocol):
    """The two partitions a deliverability decision reads.

    `JobActorState` satisfies it, and so does every selected slice a reader
    already holds, which is what lets one function answer for all of them.
    """

    @property
    def inbox(self) -> RunInboxState: ...

    @property
    def work(self) -> WorkState: ...

    @property
    def operations(self) -> OperationState: ...


def project_run_inbox(
    state: ContextState,
    *,
    position: LogPosition,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> RunInboxState:
    """Project one just-reduced canonical Message into durable Task deliveries."""

    inbox = state.inbox
    if message.meta.name == CONTEXT_MESSAGE_RECEIVED:
        item = next(
            item
            for item in state.conversation_inputs
            if item.message_id == message.meta.id
        )
        deliveries = (
            ()
            if item.assigned_run_id is None
            else (
                RunInboxDelivery(
                    run_id=item.assigned_run_id,
                    message_id=item.message_id,
                    position=position,
                ),
            )
        )
        return inbox.received(
            RunInboxFrame(
                message_id=message.meta.id,
                schema_version=schema_version,
                meta=message.meta,
                payload=message.data.model_dump(mode="json"),
            ),
            deliveries,
        )
    if message.meta.name == STEP_STARTED:
        started = require_closed_frozen_model_instance(
            message.data,
            model_type=StepStarted,
            location="task_inbox_projection.project.step_started",
        )
        inbox = reserve_step_input(inbox, started.step)
    if message.meta.name in TERMINAL_STEP_MESSAGES:
        inbox = settle_step_input(inbox, message)

    conversation = state.conversation_input(message.meta.id)
    receiver = _run_delivery(state, schema_version, message, definitions, conversation)
    if receiver is None and conversation is None:
        return inbox
    additions = (
        ()
        if receiver is None
        else (
            RunInboxDelivery(
                run_id=receiver,
                message_id=message.meta.id,
                position=position,
            ),
        )
    )
    # The frame is validated once, as a new node of the state the
    # domain-command boundary installs, so it is built here without it.
    frame = RunInboxFrame.model_construct(
        message_id=message.meta.id,
        schema_version=schema_version,
        meta=message.meta,
        payload=message.data.model_dump(mode="json"),
    )
    return inbox.received(frame, additions)


def resolve_run_delivery(
    state: ContextState,
    run: RunRecord,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> RunId | None:
    """Resolve one Message's delivery to one Task, or `None` for no delivery.

    Three steps, in order, and nothing else: a name with no registered
    presentation is invisible; the registration's declared audience selects
    the Tasks; the registration's optional admit condition narrows that
    selection. Wake is decided separately at scheduling boundaries against current state.
    """

    candidate = _run_delivery(
        state,
        schema_version,
        message,
        definitions,
        state.conversation_input(message.meta.id),
        only_run=run.invocation.run_id,
    )
    return candidate


def _run_delivery(
    state: ContextState,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
    conversation: ContextConversationInput | None,
    *,
    only_run: RunId | None = None,
) -> RunId | None:
    name = message.meta.name
    if not definitions.has_presentation(name):
        return None
    visibility = definitions.resolve_visibility(name)
    payload = (
        _declared_payload(message, schema_version, definitions)
        if declared_payload_fields(visibility)
        else None
    )
    run_id = _audience_run(visibility.audience, state, payload)
    if (
        run_id is None
        or (only_run is not None and only_run != run_id)
        or state.run_position(run_id) is None
        or (
            conversation is not None
            and conversation.channel_id is not None
            and conversation.assigned_run_id != run_id
        )
    ):
        return None
    if visibility.admit is not None:
        context = MessageVisibilityContext(
            context_id=state.record.context_id,
            run_id=run_id,
            committed_state=state,
            wait_message_view=run_wait_message_view(state, run_id, definitions),
        )
        if not visibility.admit.predicate(message, context):
            return None
    return run_id


def message_is_inbox_eligible(
    state: ContextState,
    run: RunRecord,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Whether one canonical Message belongs in this Task's next inbox."""

    return (
        resolve_run_delivery(state, run, schema_version, message, definitions)
        is not None
    )


def _declared_payload(
    message: Message,
    schema_version: SchemaVersion,
    definitions: EffectiveMessageDefinitionRegistry,
) -> BaseModel:
    definition = definitions.resolve(message.meta.name, schema_version)
    return require_closed_frozen_model_instance(
        message.data,
        model_type=definition.payload_model(),
        location=f"task_inbox_projection.declared_payload name={message.meta.name!r}",
    )


def _audience_run(
    audience: MessageAudience, state: ContextState, payload: BaseModel | None
) -> RunId | None:
    if not state.runs:
        return None
    latest = state.runs[-1].invocation.run_id
    match audience:
        case OwnRunAudience():
            return _declared_run_id(payload, audience.field, audience=audience)
        case OwnerContextAudience():
            owner = ContextId(
                _declared_value(payload, audience.field, audience=audience)
            )
            return latest if owner == state.record.context_id else None
        case OperationOriginRunAudience():
            # A historical file.show without operation ownership has no Run audience.
            if (
                payload is not None
                and getattr(payload, audience.operation_field, None) is None
            ):
                return None
            operation_id = _declared_operation_id(
                payload, audience.operation_field, audience=audience
            )
            return _operation_origin_run_id(state, operation_id)
        case DeliveryOriginRunAudience():
            delivery_id = _declared_delivery_id(
                payload, audience.delivery_field, audience=audience
            )
            # A delivery notice reaches the latest execution of the sending Context.
            return (
                latest
                if _delivery_origin_run_id(state, delivery_id) is not None
                else None
            )
        case ChannelMemberAudience():
            channel_id = _declared_channel_id(
                payload, audience.channel_field, audience=audience
            )
            return (
                latest
                if state.communication.is_member(
                    channel_id, context_endpoint_id(state.record.context_id)
                )
                else None
            )
        case ContextBroadcastAudience():
            return latest
        case NoRunAudience():
            return None
        case _:
            assert_never(audience)


def _declared_value(
    payload: BaseModel | None,
    field: str,
    *,
    audience: MessageAudience,
) -> str:
    if payload is None:
        raise ValueError(
            "task_inbox_projection: an audience declaring a payload field was "
            f"resolved without its payload; audience={audience!r} field={field!r}"
        )
    value = getattr(payload, field)
    if not isinstance(value, str):
        raise ValueError(
            "task_inbox_projection: a declared audience field holds no opaque "
            f"identifier; audience={audience!r} field={field!r} "
            f"actual_type={type(value).__qualname__!r}"
        )
    return value


def _declared_run_id(
    payload: BaseModel | None,
    field: str,
    *,
    audience: MessageAudience,
) -> RunId:
    return RunId(_declared_value(payload, field, audience=audience))


def _declared_channel_id(
    payload: BaseModel | None,
    field: str,
    *,
    audience: MessageAudience,
) -> ChannelId:
    return ChannelId(_declared_value(payload, field, audience=audience))


def _declared_operation_id(
    payload: BaseModel | None,
    field: str,
    *,
    audience: MessageAudience,
) -> OperationId:
    return OperationId(_declared_value(payload, field, audience=audience))


def _declared_delivery_id(
    payload: BaseModel | None,
    field: str,
    *,
    audience: MessageAudience,
) -> DeliveryId:
    return DeliveryId(_declared_value(payload, field, audience=audience))


def _delivery_origin_run_id(
    state: ContextState,
    delivery_id: DeliveryId,
) -> RunId | None:
    """Resolve one delivery fact to the Task that sent its Message."""

    delivery = state.delivery.get(delivery_id)
    if delivery is None:
        return None
    posted = message_by_id(state.communication, delivery.message_id)
    if posted is None:
        return None
    if isinstance(posted.content, InteractionRequestContent):
        return posted.content.run_id
    origin = posted.origin
    if origin is None or origin.context_id != state.record.context_id:
        return None
    return origin.run_id


def _operation_origin_run_id(
    state: ContextState,
    operation_id: OperationId,
) -> RunId | None:
    """Return the Task whose Step issued one recorded operation, if any.

    The Operation is the authority, and it is always present by the time this
    runs: `_record_request` commits `syscall.requested` as its own Command
    before the terminal Command whose batch carries the visible Message, so
    the record was materialized at least one batch earlier.

    Both `None` answers are the stated outcome for their case rather than an
    unhandled one. An `operation_id` naming no record means Message history
    and operation state disagree, and giving that Message to every mailbox is
    strictly worse than giving it to none. A `CodeOperationOrigin` or
    `EventOperationOrigin` names no Step at all: a Code Resource is observed
    through its own Handle and Operation records rather than as a Task Step,
    and an event code action is autonomous code rather than a Step the Agent
    is reading the mailbox of. Raising for an origin whose Step is absent is
    deliberate: `syscall_origin_is_active` makes that state unreachable at
    record time, and answering `None` would turn a genuine integrity break
    into a quietly empty mailbox.
    """

    operation = state.operations.get(operation_id)
    if operation is None:
        return None
    origin = operation.origin
    if not isinstance(origin, StepOperationOrigin):
        return None
    return state.step(origin.step_id).run_id


def deliverable_pending(
    state: DeliverableInboxState,
    run: RunRecord,
) -> tuple[RunInboxDelivery, ...]:
    """The pending deliveries this Task can still be given, in inbox order.

    Projection records who a delivery addresses. Some deliveries depend
    on state which keeps moving while they wait unread, so they are checked
    again here, against that state, every time a reader asks: a wait outcome
    against the WorkItem's current wait, and a
    `handle.ready` against the reads its owner has since made of that result,
    and a successful read's tool result against the deliveries its Task was
    already given of that same result. Every reader of
    a Task's pending deliveries asks this function; the raw `RunInboxState`
    phase reading stays inside reservation, settlement and this module.
    """

    return deliverable_among(state, run, state.inbox.pending(run.invocation.run_id))


def deliverable_among(
    state: DeliverableInboxState,
    run: RunRecord,
    pending: tuple[RunInboxDelivery, ...],
    *,
    readiness_operations: OperationState | None = None,
) -> tuple[RunInboxDelivery, ...]:
    """Which of some of one Task's pending deliveries it can still be given.

    The rule of `deliverable_pending`, asked of the deliveries a reader
    already selected rather than of every one the Task holds.
    """

    interaction_reads = (
        interaction_answer_reads(
            state.operations,
            run_id=run.invocation.run_id,
        )
        if any(
            state.inbox.frame(delivery.message_id).meta.name == MESSAGE_POSTED
            for delivery in pending
        )
        else frozenset()
    )
    return tuple(
        delivery
        for delivery in pending
        if not _delivery_is_stale(
            state,
            delivery,
            interaction_reads=interaction_reads,
            readiness_operations=readiness_operations,
        )
    )


def deliverable_wake_message_ids(
    state: ContextState,
    run: RunRecord,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[MessageId, ...]:
    """The wake-eligible half of `deliverable_pending`, in inbox order."""

    return tuple(
        delivery.message_id
        for delivery in deliverable_pending(state, run)
        if context_input_wakes(
            state, delivery.message_id, definitions, run_id=delivery.run_id
        )
    )


def _delivery_is_stale(
    state: DeliverableInboxState,
    delivery: RunInboxDelivery,
    *,
    interaction_reads: frozenset[tuple[MessageId, MessageId]],
    readiness_operations: OperationState | None = None,
) -> bool:
    """Whether one pending delivery is no longer news to its Task.

    A wait outcome is stale when it is only about waits this Task moved past;
    a readiness is stale once a newer readiness of its Handle arrived, or,
    unless it restates a settlement, once its owner's code has read that
    result; a successful read is stale once its Task was given that result
    already. A
    frame this build cannot decode at the version it was written at is
    deliverable: withholding a delivery is the answer that can leave a Task
    parked with nothing to wake it, so it is never the answer to a shape
    question.
    """

    frame = state.inbox.frame(delivery.message_id)
    if is_plugin_tool_result(frame):
        return read_was_already_delivered(
            state.inbox,
            state.operations,
            run_id=delivery.run_id,
            frame=frame,
        )
    if interaction_answer_was_read(
        interaction_reads,
        frame=frame,
    ):
        return True
    if frame.meta.name == HANDLE_READY:
        if frame.schema_version not in HANDLE_READY_DECODABLE_VERSIONS:
            return False
        ready = decode_handle_ready(frame.payload, schema_version=frame.schema_version)
        if _a_newer_readiness_arrived(state.inbox, frame, str(ready.operation_id)):
            return True
        # A read before a restated outcome existed did not read it.
        operations = (
            state.operations if readiness_operations is None else readiness_operations
        )
        return not restates_a_settlement(
            ready, frame.meta.caused_by, operations
        ) and operation_result_was_read(
            operations,
            operation_id=str(ready.operation_id),
        )
    if (
        frame.meta.name != CONTEXT_CHANGED
        or frame.schema_version != CONTEXT_CHANGED_SCHEMA_VERSION
    ):
        return False
    lines = ContextChanged.model_validate(frame.payload).lines
    return all(line_is_a_wait_outcome(line) for line in lines) and all(
        _line_is_stale(state.work, line)
        for line in lines
        if isinstance(line, WorkChangeLine)
    )


def _a_newer_readiness_arrived(
    inbox: RunInboxState, frame: RunInboxFrame, operation_id: str
) -> bool:
    """Whether a later readiness of the same Handle states its newer outcome."""

    readiness = tuple(
        named.message_id
        for named in inbox.frames_naming_operation(operation_id)
        if named.meta.name == HANDLE_READY
    )
    return bool(readiness) and readiness[-1] != frame.message_id


def _line_is_stale(work: WorkState, line: WorkChangeLine) -> bool:
    """Whether one wait-outcome line names a wait its WorkItem has moved past.

    A line that names no wait -- every line recorded before the identities
    existed -- is never stale, so history reads exactly as it did.
    """

    if line.work_item_id is None or line.registration_id is None:
        return False
    item = work.get(line.work_item_id)
    if item is None or item.phase.is_terminal:
        return True
    held = item.active_wait
    if line.transition is WorkChangeTransition.WAIT_RESOLVED:
        return held is not None and held.registration_id != line.registration_id
    return held is None or held.registration_id != line.registration_id


__all__ = [
    "DeliverableInboxState",
    "deliverable_among",
    "deliverable_pending",
    "deliverable_wake_message_ids",
    "message_is_inbox_eligible",
    "project_run_inbox",
    "resolve_run_delivery",
]
