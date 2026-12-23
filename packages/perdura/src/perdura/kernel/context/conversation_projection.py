"""Project durable conversation admission over canonical Context facts."""

from __future__ import annotations

from perdura.abi.context import ContextControlAction
from perdura.abi.execution.run_inbox_delivery import (
    InputClaim,
    InputClaimKind,
    RunInboxDeliveryPhase,
)
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    DeliveryOriginRunAudience,
    MessageVisibilityContext,
    WakeNever,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageAddressing,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import (
    INFERENCE_CONTEXT_FULL,
    CodeRunSettlement,
    InferencePhase,
)
from perdura.kernel.context.conversation import (
    ContextConversationInput,
    RunCommunicationOrigin,
)
from perdura.kernel.context.delegation import (
    AWAIT_WORK_COMPLETION,
    DELEGATION_OWNER_LOST,
    DELEGATION_SETTLED,
    WORK_CANCEL_REQUESTED,
    WORK_IDLE_REMINDED,
    DelegationSettled,
)
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.models import EventFired, EventTimerMissed
from perdura.kernel.context.events.source_failure import (
    SOURCE_FAILURE_MESSAGE_NAMES,
    source_failure_owner,
)
from perdura.kernel.context.messages import (
    CONVERSATION_INPUT_ASSIGNED,
    RUN_ADMITTED,
    ConversationInputAssigned,
    RunAdmitted,
)
from perdura.kernel.context.operation_source import calling_code, tells_its_own_end
from perdura.kernel.context.routing import INPUT_ROUTED, InputRouted
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import DELIVERY_ABANDONED, DELIVERY_SUCCEEDED
from perdura.kernel.delivery.notice_ownership import native_delivery_notice
from perdura.kernel.inbox.entries import require_inbox_entry
from perdura.kernel.inbox.inputs import (
    conversation_input,
    inbox_id,
    pending_assigned_inputs,
)
from perdura.kernel.inbox.retained import (
    retained_delivery,
    retained_delivery_position,
    retained_run_consumed,
)
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import (
    conversation_origin_run,
    open_runs,
    run_by_id,
    run_position,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.delivered_result import interaction_answer_reads
from perdura.kernel.run.inbox_models import RunInboxDelivery
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import SETTLED_RUN_PHASES, RunRecord
from perdura.kernel.syscall.messages import (
    SYSCALL_OUTCOME_UNKNOWN,
    SyscallRequested,
    SyscallSettledInError,
    SyscallSucceeded,
)
from perdura.primitive.identities import LogPosition, MessageId, OperationId, RunId

# A delegated result or its lost owner, a cancel request, an idle reminder and an inference that
# ran full reach this Agent as inputs.
OWN_INPUTS = frozenset(
    {
        DELEGATION_OWNER_LOST,
        DELEGATION_SETTLED,
        WORK_CANCEL_REQUESTED,
        WORK_IDLE_REMINDED,
        INFERENCE_CONTEXT_FULL,
    }
)


def conversation_origin_was_admitted(
    state: ContextState, origin: RunCommunicationOrigin
) -> bool:
    """Whether a Run still answers this origin.

    A Run paused before it read its input released that input, so the resume
    admits a fresh Run for it.
    """

    run = conversation_origin_run(state, origin)
    return run is not None and run.phase is not RunPhase.PAUSED


def conversation_origin_can_be_admitted(
    state: ContextState,
    origin: RunCommunicationOrigin,
    wake_message_id: MessageId | None,
) -> bool:
    """Admit an origin once, or explicitly resume its unconsumed input."""
    if not conversation_origin_was_admitted(state, origin):
        return True
    record = state.record
    if (
        record.control_action is not ContextControlAction.RESUME
        or record.control_execution_id is None
        or wake_message_id is None
        or wake_message_id != record.control_message_id
        or retained_run_consumed(state, inbox_id(state, origin.message_id))
        or any(
            run.invocation.wake_message_id == wake_message_id
            for run in legacy_runs.retained_runs(state)
        )
    ):
        return False
    paused = run_by_id(state, record.control_execution_id)
    return (
        paused.phase is RunPhase.PAUSED
        and paused.invocation.communication_origin == origin
    )


def is_completed_blocking_approval_reply(
    state: ContextState, posted: PostedCommunicationMessage
) -> bool:
    """Whether the reply belongs only to an successfully completed blocking call."""
    if (
        not isinstance(posted.content, InteractionResponseContent)
        or posted.reply_to is None
    ):
        return False
    request = message_by_id(state.communication, posted.reply_to)
    return (
        request is not None
        and isinstance(request.content, InteractionRequestContent)
        and isinstance(request.content.request, ApprovalRequest)
        and request.content.request.waits_for_decision
        and request.content.run_id is not None
        and _execution_succeeded(state, request.content.run_id)
    )


def _execution_succeeded(state: ContextState, identity: RunId) -> bool:
    admission = state.code_runs.admission_for_legacy_run(identity)
    if admission is not None and admission.lifecycle is not None:
        return admission.lifecycle.phase is InferencePhase.SUCCEEDED
    position = run_position(state, identity)
    return (
        position is not None
        and legacy_runs.run_at(state, position).phase is RunPhase.SUCCEEDED
    )


def _answers_in_kind(
    request: PostedCommunicationMessage, reply: PostedCommunicationMessage
) -> bool:
    """A text answers a message; an interaction response answers a card."""

    if isinstance(request.content, InteractionRequestContent):
        return isinstance(reply.content, InteractionResponseContent)
    return isinstance(reply.content, TextMessageContent)


def awaited_message_id(operation: OperationRecord) -> str | None:
    """The message whose answer a CodeRun operation awaits, if it awaits one.

    Awaiting a sent message's response and awaiting a card both wait for the
    first answer someone else posts to one message of this Context.
    """

    if not isinstance(operation, NativeOperationRecord) or not isinstance(
        operation.origin, CodeRunOperationOrigin
    ):
        return None
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    if operation.request.name == AWAIT_MESSAGE_REPLY:
        anchor = arguments.get("message_id")
    elif operation.request.name == InteractionOperation.GET.value:
        anchor = arguments.get("request_message_id")
    else:
        return None
    return anchor if isinstance(anchor, str) else None


def _awaits_now(state: ContextState, operation: OperationRecord) -> bool:
    """Whether live code of the current goal still waits in this operation.

    A call that outlived its code waits on for its approval by itself.
    """

    if not isinstance(origin := operation.origin, CodeRunOperationOrigin):
        return False
    active = state.code_runs.running_claim(origin.claim_message_id)
    if active is None:
        return calling_code(state, operation) is not None
    return (
        active.goal_revision == state.code_runs.goal_revision.value
        and operation.phase
        in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
    )


def _ends_wait(
    state: ContextState, item: ContextConversationInput, operation: OperationRecord
) -> bool:
    """Whether this input is what the operation waits for."""

    if operation.request.name == AWAIT_WORK_COMPLETION:
        entry = require_inbox_entry(state, item.message_id)
        arguments = operation.request.arguments
        if entry.name != DELEGATION_SETTLED or not isinstance(arguments, dict):
            return False
        settled = DelegationSettled.model_validate(entry.body)
        return (
            arguments.get("context_id") == settled.receiver_context_id
            and arguments.get("work_item_id") == settled.work_item_id
        )
    if item.channel_id is None:
        return False
    reply = state.communication.posted_message(item.source_message_id)
    if operation.authorization is not None:
        return (
            reply.reply_to in operation.authorization.request_message_ids
            and isinstance(reply.content, InteractionResponseContent)
        )
    anchor = awaited_message_id(operation)
    if anchor is None:
        return False
    if reply.reply_to != anchor or reply.sender_endpoint_id == context_endpoint_id(
        state.record.context_id
    ):
        return False
    request = message_by_id(state.communication, MessageId(anchor))
    if request is None:
        # A message sent to an Agent below is held by its receiver only; its
        # reply reaches this Agent as a received message that answers it.
        return isinstance(reply.content, TextMessageContent)
    return item.channel_id == request.channel_id and _answers_in_kind(request, reply)


def _open_to_code(state: ContextState, item: ContextConversationInput) -> bool:
    """Whether awaiting code may still take this input.

    A Run that merely holds the input has not read it. A Run opened for the
    input answers it, so the input stays with that Run.
    """

    if item.claimed:
        return False
    if item.channel_id is None:
        if any(
            run.invocation.wake_message_id == item.message_id
            for run in legacy_runs.retained_runs(state)
        ):
            return False
    elif state.has_conversation_origin(
        RunCommunicationOrigin(
            channel_id=item.channel_id,
            source_context_id=item.source_context_id,
            message_id=item.source_message_id,
        )
    ):
        return False
    if item.assigned_run_id is None:
        return True
    delivery = retained_delivery(state, item.assigned_run_id, item.message_id)
    return delivery is None or delivery.phase is RunInboxDeliveryPhase.PENDING


def claimed_answer(
    state: ContextState, operation_id: OperationId
) -> PostedCommunicationMessage | None:
    """The message this awaiting operation was recorded as the consumer of."""

    claim = _code_claim(operation_id)
    return next(
        (
            state.communication.posted_message(item.source_message_id)
            for item in state.conversation_inputs
            if item.claimed_by == claim and item.channel_id is not None
        ),
        None,
    )


def settle_awaited_inputs(state: ContextState, message: Message) -> ContextState:
    """Record awaiting code as the consumer of its input, or let the input go.

    The claim commits with whichever of the two comes second: the input or the
    wait. A wait that ends without its answer gives the input back, to other
    code that awaits it or else to the next consumer. The answer to the
    approval of a call is for that call alone and is not given back. A wait lost with its
    process keeps its input until the CodeRun settles, so the inference that
    reads the settlement can read the answer as well.
    """

    data = message.data
    if isinstance(data, SyscallSettledInError):
        if (
            message.meta.name == SYSCALL_OUTCOME_UNKNOWN
            # An answer to a call's approval was for that call alone.
            or state.operations.require(data.operation_id).authorization is not None
        ):
            return state
        claim = _code_claim(data.operation_id)
        released = frozenset(
            item.message_id
            for item in state.conversation_inputs
            if item.claimed_by == claim
        )
    elif isinstance(data, CodeRunSettlement):
        released = frozenset(data.unread_answers)
    elif isinstance(data, SyscallRequested):
        wait = state.operations.require(data.operation_id)
        if not _awaits_now(state, wait):
            return state
        taken = next(
            (
                item
                for item in state.conversation_inputs
                if _open_to_code(state, item) and _ends_wait(state, item, wait)
            ),
            None,
        )
        return state if taken is None else _with_claim(state, taken, wait)
    else:
        arrived = conversation_input(state, message.meta.id)
        return state if arrived is None else _offer_to_code(state, arrived)
    if not released:
        return state
    state = _replace_inputs(
        state,
        {
            item.message_id: item.model_copy(update={"claimed_by": None})
            for item in state.conversation_inputs
            if item.message_id in released
        },
    )
    for item in state.conversation_inputs:
        if item.message_id in released:
            state = _offer_to_code(state, item)
    return state


def _offer_to_code(state: ContextState, item: ContextConversationInput) -> ContextState:
    """Give one input to the first live wait it ends, if there is one."""

    if not _open_to_code(state, item):
        return state
    for operation in state.unsettled_operations():
        if (
            _awaits_now(state, operation)
            and _ends_wait(state, item, operation)
            # One call may wait for the answers to several approvals.
            and (
                operation.authorization is not None
                or claimed_answer(state, operation.operation_id) is None
            )
        ):
            return _with_claim(state, item, operation)
    return state


def _with_claim(
    state: ContextState, item: ContextConversationInput, operation: OperationRecord
) -> ContextState:
    claim = _code_claim(operation.operation_id)
    return _replace_inputs(
        state, {item.message_id: item.model_copy(update={"claimed_by": claim})}
    )


def _code_claim(operation_id: OperationId) -> InputClaim:
    return InputClaim(kind=InputClaimKind.CODE, consumer_id=str(operation_id))


def _replace_inputs(
    state: ContextState, replacements: dict[MessageId, ContextConversationInput]
) -> ContextState:
    return state.model_copy(
        update={
            "conversation_inputs": tuple(
                replacements.get(item.message_id, item)
                for item in state.conversation_inputs
            )
        }
    )


def conversation_candidate_runs(
    state: ContextState, posted: PostedCommunicationMessage
) -> tuple[RunRecord, ...]:
    if (
        isinstance(posted.content, InteractionResponseContent)
        and posted.reply_to is not None
    ):
        request = message_by_id(state.communication, posted.reply_to)
        if (
            request is not None
            and isinstance(request.content, InteractionRequestContent)
            and request.content.run_id is not None
        ):
            owner = run_by_id(state, request.content.run_id)
            if owner.phase in {
                RunPhase.QUEUED,
                RunPhase.RUNNING,
                RunPhase.PAUSING,
            }:
                return (owner,)
    return tuple(
        run
        for run in open_runs(state)
        if run.phase in {RunPhase.QUEUED, RunPhase.RUNNING}
        and not is_idle_maintenance(run.invocation)
        and run.responsible_endpoint_id == state.record.responsible_endpoint_id
    )


def _consume_awaited_input(state: ContextState, fact: SyscallSucceeded) -> ContextState:
    """Keep the operation whose result returned an input as its consumer."""

    operation = state.operations.require(fact.operation_id)
    if not isinstance(operation, NativeOperationRecord) or not isinstance(
        operation.origin, CodeRunOperationOrigin
    ):
        return state
    value = fact.result.value
    if not isinstance(value, dict):
        return state
    if operation.request.name == AWAIT_MESSAGE_REPLY:
        answer = claimed_answer(state, fact.operation_id)
        if answer is None or answer.message_id != value.get("message_id"):
            raise ValueError("Recorded CodeRun reply must be the input its wait took")
        return state
    if operation.request.name == AWAIT_WORK_COMPLETION:
        returned = value.get("claimed_input")
    elif operation.request.name == InteractionOperation.GET.value:
        returned = value.get("message_id")
    else:
        return state
    # Several waits can return one card's answer or one WorkItem's end. The
    # first to return it is its consumer.
    claim = _code_claim(fact.operation_id)
    return _replace_inputs(
        state,
        {
            item.message_id: item.model_copy(update={"claimed_by": claim})
            for item in state.conversation_inputs
            if item.source_message_id == returned
            and item.claimed_by is not None
            and item.claimed_by.kind is InputClaimKind.CODE
            and (
                holder := state.operations.get(OperationId(item.claimed_by.consumer_id))
            )
            is not None
            and _awaits_now(state, holder)
        },
    )


def claim_input(
    state: ContextState, input_id: object, claim: InputClaim
) -> ContextState:
    """Record the one consumer of an input no execution and no consumer holds."""

    if not any(
        item.source_message_id == input_id and item.unowned
        for item in state.conversation_inputs
    ):
        return state
    return state.model_copy(
        update={
            "conversation_inputs": tuple(
                item.model_copy(update={"claimed_by": claim})
                if item.source_message_id == input_id and item.unowned
                else item
                for item in state.conversation_inputs
            )
        }
    )


def project_conversation_input(
    state: ContextState,
    *,
    position: LogPosition,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> ContextState:
    if (
        isinstance(message.data, CodeRunSettlement)
        and message.data.decision is not None
        and message.data.wakes
    ):
        return _own_input(state, position=position, message=message)
    if isinstance(message.data, SyscallSucceeded):
        state = _consume_awaited_input(state, message.data)
    if isinstance(message.data, SyscallSucceeded | SyscallSettledInError):
        operation = state.operations.require(message.data.operation_id)
        if tells_its_own_end(state, operation):
            return _own_input(state, position=position, message=message)
        return state
    if message.meta.name in SOURCE_FAILURE_MESSAGE_NAMES:
        # A source stated refused, unavailable or restored is news the Agent
        # acts on, so it opens an execution the way a directed message does.
        if source_failure_owner(message) != state.record.context_id:
            return state
        return _own_input(state, position=position, message=message)
    if message.meta.name == EVENT_TIMER_MISSED:
        # Missed timer firings are told to the owner whatever the action, so
        # they open an execution the way a firing without an action does.
        missed = require_closed_frozen_model_instance(
            message.data, model_type=EventTimerMissed, location="context.input.missed"
        )
        if missed.owner_context_id != state.record.context_id:
            return state
        return _own_input(state, position=position, message=message)
    if native_delivery_notice(state, message.data) or message.meta.name in OWN_INPUTS:
        return _own_input(state, position=position, message=message)
    if message.meta.name in {DELIVERY_SUCCEEDED, DELIVERY_ABANDONED}:
        # Other delivery outcomes are not inputs: an activation greeting
        # reports through its activation unless it needs a person's action,
        # and interaction requests and Dashboard deliveries through their own
        # results.
        return state
    if message.meta.name == INPUT_ROUTED:
        routed = require_closed_frozen_model_instance(
            message.data, model_type=InputRouted, location="context.input.routed"
        )
        if routed.refused is not None:
            return state
        return claim_input(
            state,
            routed.input_message_id,
            InputClaim(
                kind=InputClaimKind.ROUTED,
                consumer_id=str(routed.target_context_id),
            ),
        )
    if message.meta.name == EVENT_FIRED:
        fired = require_closed_frozen_model_instance(
            message.data, model_type=EventFired, location="context.input.event"
        )
        if fired.claimed_input is not None:
            state = claim_input(
                state,
                fired.claimed_input,
                InputClaim(
                    kind=InputClaimKind.SUBSCRIPTION,
                    consumer_id=str(fired.subscription_id),
                ),
            )
        if (
            fired.action is not None
            or state.events.require(fired.subscription_id).subscription.owner_context_id
            != state.record.context_id
        ):
            return state
        return _own_input(state, position=position, message=message)
    if message.meta.name != MESSAGE_POSTED:
        if not definitions.has_visibility(message.meta.name):
            return state
        visibility = definitions.resolve_visibility(message.meta.name)
        if not isinstance(
            visibility.audience, (ContextBroadcastAudience, DeliveryOriginRunAudience)
        ) or isinstance(visibility.wake, WakeNever):
            return state
        # A direct native Context has no Run receiver. Its committed facts are
        # candidates in the Context's own inbox; wake readiness is decided at
        # the scheduling boundary as for every other input.
        if legacy_runs.retained_runs(state) and not any(
            item.origin.run_id is None
            or run_position(state, item.origin.run_id) is None
            for item in state.code_runs.admissions
        ):
            return state
        context = MessageVisibilityContext(
            context_id=state.record.context_id, committed_state=state
        )
        if visibility.admit is not None and not visibility.admit.predicate(
            message, context
        ):
            return state
        return _own_input(state, position=position, message=message)
    return _project_posted_input(state, position=position, message=message)


def _own_input(
    state: ContextState, *, position: LogPosition, message: Message
) -> ContextState:
    """A Context's own runtime fact as an execution input, like a firing."""

    owner = next(
        (
            run
            for run in open_runs(state)
            if run.phase in {RunPhase.QUEUED, RunPhase.RUNNING}
            and state.code_runs.admission_for_legacy_run(run.invocation.run_id) is None
            and not is_idle_maintenance(run.invocation)
        ),
        None,
    )
    return state.model_copy(
        update={
            "conversation_inputs": (
                *state.conversation_inputs,
                ContextConversationInput(
                    message_id=message.meta.id,
                    source_context_id=state.record.context_id,
                    source_message_id=message.meta.id,
                    position=position,
                    assigned_run_id=None if owner is None else owner.invocation.run_id,
                ),
            ),
        }
    )


def _project_posted_input(
    state: ContextState, *, position: LogPosition, message: Message
) -> ContextState:
    posted = message_by_id(state.communication, message.meta.id)
    if posted is None:
        raise ValueError("Committed conversation message is absent")
    if not isinstance(
        posted.content,
        (TextMessageContent, MediaMessageContent, InteractionResponseContent),
    ):
        return state
    own = context_endpoint_id(state.record.context_id)
    if (
        posted.addressing is not MessageAddressing.DIRECTED
        or posted.sender_endpoint_id == own
        or not state.communication.is_member(posted.channel_id, own)
    ):
        return state
    candidates = conversation_candidate_runs(state, posted)
    assigned = candidates[0].invocation.run_id if len(candidates) == 1 else None
    item = ContextConversationInput(
        message_id=message.meta.id,
        source_context_id=state.record.context_id,
        source_message_id=message.meta.id,
        channel_id=posted.channel_id,
        position=position,
        assigned_run_id=assigned,
    )
    return state.model_copy(
        update={
            "conversation_inputs": (*state.conversation_inputs, item),
        }
    )


def assign_conversation_input(state: ContextState, message: Message) -> ContextState:
    if message.meta.name == RUN_ADMITTED:
        admitted = require_closed_frozen_model_instance(
            message.data, model_type=RunAdmitted, location="conversation.admitted"
        )
        origin = admitted.run.invocation.communication_origin
        if origin is None:
            return state
        run_id = admitted.run.invocation.run_id
    elif message.meta.name == CONVERSATION_INPUT_ASSIGNED:
        assigned = require_closed_frozen_model_instance(
            message.data,
            model_type=ConversationInputAssigned,
            location="conversation.assigned",
        )
        if assigned.context_id != state.record.context_id:
            raise ValueError("Conversation assignment belongs to another Context")
        origin = assigned.origin
        run_id = assigned.run_id
        run_by_id(state, run_id)
    else:
        return state
    item = next(
        (
            item
            for item in state.conversation_inputs
            if item.source_message_id == origin.message_id
            and item.source_context_id == origin.source_context_id
            and item.channel_id == origin.channel_id
        ),
        None,
    )
    if item is None or not item.unowned:
        raise ValueError("Conversation admission must assign exactly one pending input")
    delivery = RunInboxDelivery(
        run_id=run_id,
        message_id=item.message_id,
        position=item.position,
    )
    return state.model_copy(
        update={
            "inbox": state.inbox.with_deliveries_added((delivery,)),
            "conversation_inputs": tuple(
                candidate.model_copy(update={"assigned_run_id": run_id})
                if candidate.message_id == item.message_id
                else candidate
                for candidate in state.conversation_inputs
            ),
        }
    )


def reconcile_settled_conversation_input(
    state: ContextState, message: Message
) -> ContextState:
    """Release the inputs no Run answers, once the Inbox has the message.

    A Run holds an input through its delivery. A fact the Inbox delivers to no
    Run has none, so it waits for a Run of its own, not for the one now open.
    """

    replacements: dict[MessageId, ContextConversationInput] = {}
    arrived = conversation_input(state, message.meta.id)
    if (
        arrived is not None
        and arrived.channel_id is None
        and arrived.assigned_run_id is not None
        and retained_delivery_position(
            state, arrived.assigned_run_id, arrived.message_id
        )
        is None
    ):
        replacements[arrived.message_id] = arrived.model_copy(
            update={"assigned_run_id": None}
        )
    for item, run_id in pending_assigned_inputs(state):
        if run_by_id(state, run_id).phase not in SETTLED_RUN_PHASES:
            continue
        posted = (
            None
            if item.channel_id is None
            else state.communication.posted_message(item.source_message_id)
        )
        if (
            posted is not None
            and posted.reply_to is not None
            and (
                posted.reply_to,
                item.message_id,
            )
            in interaction_answer_reads(state.operations, run_id=run_id)
        ):
            continue
        if posted is not None and is_completed_blocking_approval_reply(state, posted):
            continue
        replacements[item.message_id] = item.model_copy(
            update={"assigned_run_id": None}
        )
    if not replacements:
        return state
    return state.model_copy(
        update={
            "conversation_inputs": tuple(
                replacements.get(item.message_id, item)
                for item in state.conversation_inputs
            )
        }
    )
