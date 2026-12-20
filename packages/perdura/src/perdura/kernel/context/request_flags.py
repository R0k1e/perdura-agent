"""Which request's flags the Run opened for one input works under.

A person's message starts a request of its own, under the Instance's settings.
Every other input continues work, so its Run carries the sandbox and approval
of the request that started that work, until the goal changes.
"""

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationRecord
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    INFERENCE_CONTEXT_FULL,
    CodeRunId,
    CodeRunSettlement,
    CodeRunStillRunning,
    InferenceContextFull,
)
from perdura.kernel.context.delegation import (
    DELEGATION_SETTLED,
    WORK_CANCEL_REQUESTED,
    WORK_IDLE_REMINDED,
    DelegationSettled,
    WorkCancelRequested,
    WorkIdleReminded,
)
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.models import EventFired, EventTimerMissed
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.handle_ready import HANDLE_READY, decode_handle_ready
from perdura.kernel.run.inbox_models import RunInboxFrame
from perdura.kernel.run.runtime_projection import (
    explicit_run_security,
    narrowest_flags,
    requesting_run,
)
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import MessageId, OperationId, RunId, WorkItemId

# An input that starts a request of its own.
_OWN = RequestFlags()


def carried_flags(
    state: ContextState,
    input_message_id: MessageId | None,
    *,
    recovery_of: RunId | None,
    instance: RequestFlags,
) -> RequestFlags:
    """The flags of the Run that answers this input.

    An input whose request cannot be found takes the narrowest flags any
    request of this goal had, the Instance's included.
    """

    if recovery_of is not None:
        return _run_flags(state, recovery_of)
    if (not state.runs and state.record.layer is not AgentRole.CHILD) or (
        input_message_id is not None and state.is_opening_input(input_message_id)
    ):
        return _opening_flags(state)
    if input_message_id is None:
        return _OWN
    source = _source(state, input_message_id)
    if isinstance(source, RequestFlags):
        return source
    if source is not None and state.run_position(source) is not None:
        return _run_flags(state, source)
    return narrowest_flags(
        (_OWN, *(_run_flags(state, run.invocation.run_id) for run in state.runs)),
        instance=instance,
    )


def _opening_flags(state: ContextState) -> RequestFlags:
    """What the creation stated for its own request, never a later setting."""

    record = state.record
    if record.permission_goal_epoch != INITIAL_PERMISSION_GOAL_EPOCH or not (
        (record.creation_requires_activation and record.creation_message_id is not None)
        or record.layer is AgentRole.CHILD
    ):
        return _OWN
    settings = record.declarations.settings
    return RequestFlags(sandbox=settings.sandbox, approval=settings.approval)


def _run_flags(state: ContextState, run_id: RunId) -> RequestFlags:
    run = state.run(run_id)
    if run.permission_goal_epoch != state.record.permission_goal_epoch:
        return _OWN
    return explicit_run_security(run.configuration)


def _source(state: ContextState, input_id: MessageId) -> RequestFlags | RunId | None:
    """The Run whose work an input continues, flags of its own, or None."""

    received = state.conversation_input(input_id)
    posted = message_by_id(
        state.communication,
        input_id if received is None else received.source_message_id,
    )
    if posted is not None:
        return _message_source(state, posted)
    if input_id == state.record.control_message_id:
        return state.record.control_execution_id
    ended = next(
        (run for run in reversed(state.runs) if run.transition_message_id == input_id),
        None,
    )
    if ended is not None:
        return ended.invocation.run_id
    if not state.inbox.has_frame(input_id):
        return None
    return _fact_source(state, state.inbox.frame(input_id))


def _fact_source(
    state: ContextState, frame: RunInboxFrame
) -> RequestFlags | RunId | None:
    name, payload = frame.meta.name, frame.payload
    if name == CONTEXT_METADATA_CHANGED:
        return _OWN
    if name == CODE_RUN_SETTLED:
        return _code_source(
            state, CodeRunSettlement.model_validate(payload).claim.code_run_id
        )
    if name == CODE_RUN_STILL_RUNNING:
        return _code_source(
            state, CodeRunStillRunning.model_validate(payload).code_run_id
        )
    if name == INFERENCE_CONTEXT_FULL:
        return InferenceContextFull.model_validate(payload).inference_origin.run_id
    if name == WORK_IDLE_REMINDED:
        return WorkIdleReminded.model_validate(payload).after_run_id
    if name == DELEGATION_SETTLED:
        delegation = state.delegation(
            DelegationSettled.model_validate(payload).delegation_id
        )
        return (
            None if delegation is None else _code_source(state, delegation.code_run_id)
        )
    if name == WORK_CANCEL_REQUESTED:
        return _work_source(
            state, WorkCancelRequested.model_validate(payload).work_item_id
        )
    if name == EVENT_FIRED:
        fired = EventFired.model_validate(payload)
        return requesting_run(state, None, fired.subscription_id)
    if name == EVENT_TIMER_MISSED:
        missed = EventTimerMissed.model_validate(payload)
        return requesting_run(state, None, missed.subscription_id)
    if name == HANDLE_READY:
        ready = decode_handle_ready(payload, schema_version=frame.schema_version)
        return _call_source(state, state.operations.get(ready.operation_id))
    if name in CALL_END_MESSAGE_NAMES and isinstance(payload, dict):
        return _call_source(
            state, state.operations.get(OperationId(str(payload.get("operation_id"))))
        )
    return None


def _message_source(
    state: ContextState, posted: PostedCommunicationMessage
) -> RequestFlags | RunId | None:
    if isinstance(posted.content, InteractionResponseContent):
        # An answer to a card goes on with the work that asked.
        return None if posted.reply_to is None else _author(state, posted.reply_to)
    if posted.request_flags is not None:
        return posted.request_flags
    sender = state.communication.endpoint(posted.sender_endpoint_id).endpoint.descriptor
    if (
        not isinstance(sender, ContextEndpointDescriptor)
        or sender.context_id == state.record.parent_context_id
    ):
        return _OWN
    # An Agent below reports on what it was asked to do.
    return None if posted.reply_to is None else _author(state, posted.reply_to)


def _author(state: ContextState, message_id: MessageId) -> RunId | None:
    """The Run whose work posted one message, here or into an Agent below."""

    posted = message_by_id(state.communication, message_id)
    if posted is not None:
        if posted.sender_endpoint_id != context_endpoint_id(state.record.context_id):
            return None
        if posted.code_run_id is not None:
            return _code_source(state, CodeRunId(posted.code_run_id))
        if isinstance(posted.content, InteractionRequestContent):
            return posted.content.run_id
        return None
    delegation = next(
        (item for item in state.delegations if item.request_message_id == message_id),
        None,
    )
    if delegation is not None:
        return _code_source(state, delegation.code_run_id)
    # The receiver alone keeps a message sent to an Agent below; the call that
    # sent it names it in its result.
    return next(
        (
            _call_source(state, operation)
            for operation in reversed(state.operations.operations)
            if operation.result is not None
            and isinstance(value := operation.result.value, dict)
            and value.get("message_id") == str(message_id)
        ),
        None,
    )


def _call_source(
    state: ContextState, operation: OperationRecord | None
) -> RunId | None:
    if operation is None:
        return None
    if not isinstance(origin := operation.origin, CodeRunOperationOrigin):
        return operation.run_id
    return next(
        (
            requesting_run(state, record.run_id, record.subscription_id)
            for record in reversed(state.code_runs.records)
            if record.claim_id == origin.claim_message_id
        ),
        None,
    )


def _code_source(state: ContextState, code_run_id: CodeRunId | None) -> RunId | None:
    record = None if code_run_id is None else state.code_runs.record(code_run_id)
    if record is None:
        return None
    return requesting_run(state, record.run_id, record.subscription_id)


def _work_source(
    state: ContextState, work_item_id: WorkItemId
) -> RequestFlags | RunId | None:
    """The latest Run that worked on an item, else the request that asked for it."""

    for record in reversed(state.code_runs.records):
        if work_item_id in record.work_item_ids:
            return requesting_run(state, record.run_id, record.subscription_id)
    item = state.work.get(work_item_id)
    if item is None or item.delegation is None:
        return None
    posted = message_by_id(state.communication, item.delegation.request_message_id)
    return None if posted is None else _message_source(state, posted)


__all__ = ["carried_flags"]
