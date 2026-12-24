"""Messages that wait for the Agent while one of its inferences runs."""

from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.models import InteractionResponseContent
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunOrigin
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.conversation_projection import (
    conversation_origin_can_be_admitted,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import runs as legacy_runs
from perdura.primitive.identities import MessageId, OccurredAt


def messages_waiting_for_inference(
    state: ContextState, *, since: OccurredAt
) -> tuple[MessageId, ...]:
    """Messages from someone else posted after `since`, oldest first.

    Each is named by the id of the message as it was posted, the one
    `me.get` reads: a message from another Context arrives as an Inbox frame
    of its own, whose id names no message.

    An inference claims the messages pending when it starts; one posted after
    it waits for the next inference, which answers it. Answers to the Agent's
    own questions are left out: the code or call that asked reads them.
    Events and deliveries are not listed: a running inference reads them in
    its next request, so they never wait for another one.
    """

    taken: set[MessageId] = {
        run.invocation.wake_message_id
        for run in legacy_runs.retained_runs(state)
        if run.invocation.wake_message_id is not None
    }
    for admission in state.code_runs.admissions:
        # What an admitted inference answers or carries is its own.
        taken.update(
            (
                admission.request_message_id,
                admission.origin.input_message_id,
                *admission.additional_input_ids,
            )
        )
    own = context_endpoint_id(state.record.context_id)
    waiting: list[MessageId] = []
    # A waiting message is unclaimed, and so live.
    for item in sorted(state.inbox.entries, key=lambda entry: int(entry.position)):
        if (
            item.channel_id is None
            or not item.unowned
            or item.message_id in taken
            or item.source_message_id in taken
        ):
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
        if conversation_origin_can_be_admitted(state, origin, None):
            waiting.append(item.source_message_id)
    return tuple(waiting)


def messages_ending_code_window(
    state: ContextState, code_run_id: CodeRunId
) -> tuple[MessageId, ...]:
    """What ends the window of an inference waiting for `code_run_id`.

    A message from someone else posted after the call was made: what came
    before it was in the request the model answered with the call. A
    Maintenance inference answers no one, so nothing ends its window early:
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
    return messages_waiting_for_inference(
        state, since=max(admission.admitted_at, record.submitted_at)
    )


__all__ = ["messages_ending_code_window", "messages_waiting_for_inference"]
