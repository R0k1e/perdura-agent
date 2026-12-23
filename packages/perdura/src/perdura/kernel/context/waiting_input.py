"""Inputs that would wake the Agent while one of its inferences runs."""

from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunOrigin
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.conversation_projection import (
    conversation_origin_can_be_admitted,
)
from perdura.kernel.context.execution_input import (
    pending_context_event_origins,
    pending_context_wake_deliveries,
)
from perdura.kernel.context.state import ContextHistoryNotLoaded, ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.primitive.identities import MessageId, OccurredAt


def inputs_waiting_for_inference(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    since: OccurredAt,
) -> tuple[MessageId, ...]:
    """Inputs that would wake the Agent and arrived after `since`, oldest first.

    An inference claims every pending input when it starts; what arrives
    after it waits for the next one. These are a message from someone else,
    or an event or delivery that wakes the Agent. Answers to the Agent's own
    questions are left out: the code or call that asked reads them.
    """

    triggered = {run.invocation.wake_message_id for run in state.runs}
    for admission in state.code_runs.admissions:
        # What an admitted inference answers or carries is its own.
        triggered.update(
            (
                admission.request_message_id,
                admission.origin.input_message_id,
                *admission.additional_input_ids,
            )
        )
    own = context_endpoint_id(state.record.context_id)
    waiting: list[tuple[int, MessageId]] = []
    for item in state.conversation_inputs:
        if item.channel_id is None or not item.unowned:
            continue
        posted = state.communication.posted_message(item.source_message_id)
        if (
            posted.occurred_at <= since
            or posted.sender_endpoint_id == own
            or isinstance(posted.content, InteractionResponseContent)
        ):
            continue
        origin = RunCommunicationOrigin(
            channel_id=item.channel_id,
            source_context_id=item.source_context_id,
            message_id=item.source_message_id,
        )
        if (
            item.message_id not in triggered
            and item.source_message_id not in triggered
            and conversation_origin_can_be_admitted(state, origin, None)
        ):
            waiting.append((int(item.position), item.message_id))
    try:
        events = pending_context_event_origins(state, definitions)
        deliveries = pending_context_wake_deliveries(state, definitions)
    except ContextHistoryNotLoaded:
        # Judging these reads history this state does not hold; the next
        # inference reads them either way.
        events, deliveries = (), ()
    conversations = {
        item.message_id
        for item in state.conversation_inputs
        if item.channel_id is not None
    }
    waiting.extend(
        (int(item.position), item.message_id)
        for item in events
        if item.message_id not in triggered
        and _arrived_after(state, item.message_id, since)
    )
    waiting.extend(
        (int(item.position), item.message_id)
        for item in deliveries
        if not state.inbox.has_consumed(item.message_id)
        and item.message_id not in conversations | triggered
        and _arrived_after(state, item.message_id, since)
    )
    return tuple(dict.fromkeys(message_id for _, message_id in sorted(waiting)))


def inputs_waiting_for_code_window(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
    code_run_id: CodeRunId,
) -> tuple[MessageId, ...]:
    """What ends the window of an inference waiting for `code_run_id`.

    Input that would wake the Agent and arrived after the call was made:
    what came before it was in the request the model answered with the call.
    A Maintenance inference answers no one, so nothing ends its window early:
    what arrives meanwhile waits for the full inference after it.
    """

    record = state.code_runs.record(code_run_id)
    if (
        record is None
        or record.origin is not CodeRunOrigin.INFERENCE
        or record.inference_id is None
    ):
        return ()
    admission = state.code_runs.inference_admission(record.inference_id)
    if admission is None or admission.maintenance:
        return ()
    return inputs_waiting_for_inference(
        state, definitions, since=max(admission.admitted_at, record.submitted_at)
    )


def _arrived_after(
    state: ContextState, message_id: MessageId, since: OccurredAt
) -> bool:
    return (
        state.inbox.has_frame(message_id)
        and state.inbox.frame(message_id).meta.at > since
    )


__all__ = ["inputs_waiting_for_code_window", "inputs_waiting_for_inference"]
