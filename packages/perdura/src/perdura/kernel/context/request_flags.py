"""Which request's flags the Run opened for one input works under.

A person's message starts a request of its own, under the Instance's settings.
Every other input continues work, so its Run carries the sandbox and approval
of the request that started that work, until the goal changes. `INPUT_FLAGS`
names each kind of input once and says where it takes them from.
"""

from collections.abc import Callable, Mapping

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.notice.message_name import MessageName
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
    InferenceAdmission,
    InferenceContextFull,
)
from perdura.kernel.context.delegation import (
    DELEGATION_OWNER_LOST,
    DELEGATION_SETTLED,
    WORK_CANCEL_REQUESTED,
    WORK_IDLE_REMINDED,
    DelegationOwnerLost,
    DelegationSettled,
    WorkCancelRequested,
    WorkIdleReminded,
)
from perdura.kernel.context.events.messages import EVENT_FIRED, EVENT_TIMER_MISSED
from perdura.kernel.context.events.models import EventFired, EventTimerMissed
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.models import INITIAL_PERMISSION_GOAL_EPOCH
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.skill.commands import (
    RUN_SKILL_ACTIVATED,
    RUN_SKILL_DEACTIVATED,
    RunSkillActivated,
    RunSkillDeactivated,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_SUCCEEDED,
    DeliveryAbandoned,
    DeliverySucceeded,
)
from perdura.kernel.execution.step_report_body import STEP_REPORT, StepReport
from perdura.kernel.inbox.entries import InboxEntry, inbox_entry
from perdura.kernel.inbox.inputs import conversation_input, is_opening_input
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import open_runs, run_by_id, run_position
from perdura.kernel.operation.handle_ready import HANDLE_READY, decode_handle_ready
from perdura.kernel.run.runtime_projection import (
    admitted_request_flags,
    narrowest_flags,
    requesting_run,
    subscription_flags,
)
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.primitive.identities import (
    MessageId,
    OperationId,
    RunId,
    SubscriptionId,
    WorkItemId,
)

# An input that starts a request of its own.
_OWN = RequestFlags()

# What states the flags of one input: flags of its own, or the Run it goes on
# from. The narrowest of several counts; none means the input names no source.
_Source = RequestFlags | InferenceAdmission | RunId
_Sources = tuple[_Source, ...]


def carried_flags(
    state: ContextState,
    input_message_id: MessageId | None,
    *,
    recovery_of: RunId | None,
    instance: RequestFlags,
) -> RequestFlags:
    """The flags of the Run that answers this input."""

    return narrowest_flags(
        (
            _source_flags(state, item)
            for item in _sources(state, input_message_id, recovery_of)
        ),
        instance=instance,
    )


def configurations_read_for_flags(
    state: ContextState,
    input_message_id: MessageId | None,
    *,
    recovery_of: RunId | None,
) -> tuple[RunId, ...]:
    """The Runs whose configuration `carried_flags` reads for this input.

    A Run admitted since Runs record their flags is never one of them.
    """

    return tuple(
        dict.fromkeys(
            item
            for item in _sources(state, input_message_id, recovery_of)
            if not isinstance(item, (RequestFlags, InferenceAdmission))
            and state.code_runs.admission_for_legacy_run(item) is None
            and run_by_id(state, item).request_flags is None
        )
    )


def posted_flags(
    state: ContextState, posted: PostedCommunicationMessage
) -> RequestFlags | None:
    """The flags of this Agent's work that posted one message, if it is known."""

    if posted.code_run_id is not None:
        record = state.code_runs.record(CodeRunId(posted.code_run_id))
        if record is not None and record.limit is not None:
            return record.limit.flags
    source = next(iter(_author_sources(state, posted.message_id)), None)
    return None if source is None else _source_flags(state, source)


def posting_request(
    state: ContextState, posted: PostedCommunicationMessage
) -> RunId | None:
    """The Run whose request one message of this Agent was posted for, if known."""

    return _author(state, posted.message_id)


def _sources(
    state: ContextState, input_message_id: MessageId | None, recovery_of: RunId | None
) -> _Sources:
    if recovery_of is not None:
        return _known(state, recovery_of) or (recovery_of,)
    if (
        not legacy_runs.retained_runs(state)
        and not state.code_runs.admissions
        and state.record.layer is not AgentRole.CHILD
    ) or (input_message_id is not None and is_opening_input(state, input_message_id)):
        return (_opening_flags(state),)
    if input_message_id is None:
        return (_OWN,)
    return _input_sources(state, input_message_id) or _unnamed_sources(state)


def _unnamed_sources(state: ContextState) -> _Sources:
    """The sources of an input that names none, as older records have it.

    Its work may be any that has not ended, or the latest.
    """

    active = state.code_runs.active_inference()
    sources: _Sources = (
        _OWN,
        *(run.invocation.run_id for run in legacy_runs.retained_runs(state)[-1:]),
        *(run.invocation.run_id for run in open_runs(state)),
        *state.code_runs.admissions[-1:],
        *(() if active is None else (active,)),
        *(
            source
            for claim in state.code_runs.running
            for source in _code(state, claim.code_run_id)
        ),
        *(
            source
            for operation in state.operations.operations
            if operation.phase is not OperationPhase.SETTLED
            for source in _call(state, operation)
        ),
    )

    unique: dict[object, _Source] = {}
    for source in sources:
        key = (
            (InferenceAdmission, source.origin.operation_id)
            if isinstance(source, InferenceAdmission)
            else source
        )
        unique.setdefault(key, source)
    return tuple(unique.values())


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


def _run_epoch(state: ContextState, run_id: RunId) -> int:
    admission = state.code_runs.admission_for_legacy_run(run_id)
    return (
        run_by_id(state, run_id).permission_goal_epoch
        if admission is None
        else admission.permission_goal_epoch
    )


def _run_flags(state: ContextState, run_id: RunId) -> RequestFlags:
    if _run_epoch(state, run_id) != state.record.permission_goal_epoch:
        return _OWN
    return admitted_request_flags(state, run_id)


def _source_flags(state: ContextState, source: _Source) -> RequestFlags:
    if isinstance(source, RequestFlags):
        return source
    if isinstance(source, InferenceAdmission):
        return (
            source.request_flags
            if source.permission_goal_epoch == state.record.permission_goal_epoch
            else _OWN
        )
    return _run_flags(state, source)


def _known(state: ContextState, run_id: RunId | None) -> _Sources:
    if run_id is None:
        return ()
    admission = state.code_runs.admission_for_legacy_run(run_id)
    if admission is not None:
        return (admission,)
    return () if run_position(state, run_id) is None else (run_id,)


def _inference_source(
    state: ContextState, inference_id: OperationId
) -> tuple[InferenceAdmission, ...]:
    admission = state.code_runs.inference_admission(inference_id)
    if admission is None:
        raise ValueError("The input's originating Inference is absent")
    return (admission,)


def _inference_full_source(state: ContextState, entry: InboxEntry) -> _Sources:
    origin = InferenceContextFull.model_validate(entry.body).inference_origin
    if (
        origin.run_id is not None
        and state.code_runs.inference_admission(origin.operation_id) is None
    ):
        return _known(state, origin.run_id)
    return _inference_source(state, origin.operation_id)


def _idle_source(state: ContextState, entry: InboxEntry) -> _Sources:
    reminder = WorkIdleReminded.model_validate(entry.body)
    return (
        _known(state, reminder.after_run_id)
        if reminder.after_inference_id is None
        else _inference_source(state, reminder.after_inference_id)
    )


def _input_sources(state: ContextState, input_id: MessageId) -> _Sources:
    received = conversation_input(state, input_id)
    posted = message_by_id(
        state.communication,
        input_id if received is None else received.source_message_id,
    )
    if posted is not None:
        return _message(state, posted)
    if input_id == state.record.control_message_id:
        if state.record.control_inference_id is not None:
            return _inference_source(state, state.record.control_inference_id)
        return _known(state, state.record.control_execution_id)
    ended_inference = next(
        (
            admission
            for admission in reversed(state.code_runs.admissions)
            if admission.lifecycle is not None
            and admission.lifecycle.terminal_message_id == input_id
        ),
        None,
    )
    if ended_inference is not None:
        return (ended_inference,)
    ended = next(
        (
            run
            for run in reversed(legacy_runs.retained_runs(state))
            if run.transition_message_id == input_id
        ),
        None,
    )
    if ended is not None:
        return (ended.invocation.run_id,)
    entry = inbox_entry(state, input_id)
    if entry is None:
        return ()
    named = INPUT_FLAGS.get(entry.name, _plugin_fact)
    return () if named is None else named(state, entry)


def _message(state: ContextState, posted: PostedCommunicationMessage) -> _Sources:
    asked = () if posted.reply_to is None else _author_sources(state, posted.reply_to)
    if isinstance(posted.content, InteractionResponseContent):
        # An answer to a card goes on with the work that asked.
        return asked
    sender = state.communication.endpoint(posted.sender_endpoint_id).endpoint.descriptor
    if not isinstance(sender, ContextEndpointDescriptor):
        return (posted.request_flags or _OWN,)
    from_parent = sender.context_id == state.record.parent_context_id
    # A child and its parent share one Workspace; Personal shares none.
    layer = state.record.layer
    shared = (
        layer is AgentRole.CHILD if from_parent else layer is not AgentRole.PERSONAL
    )
    stated = posted.request_flags if shared else _OWN
    if from_parent:
        return (_OWN, stated or _OWN)
    # Another Agent goes on with the work that asked it, within the flags of
    # the work it sent this from.
    request = asked
    if stated is None:
        return request
    if stated.stated:
        return (*(request or (_OWN,)), stated)
    return request or (_OWN,)


def _code(state: ContextState, code_run_id: CodeRunId | None) -> _Sources:
    record = None if code_run_id is None else state.code_runs.record(code_run_id)
    if record is None:
        return ()
    admission = state.code_runs.admitted_inference_for_code_run(record.code_run_id)
    if admission is not None:
        return (admission,)
    if record.run_id is None and record.subscription_id is not None:
        return _subscription(state, record.subscription_id)
    return _known(state, record.run_id)


def _runs(sources: _Sources) -> tuple[RunId, ...]:
    return tuple(
        item
        for item in sources
        if not isinstance(item, (RequestFlags, InferenceAdmission))
    )


def _call(state: ContextState, operation: OperationRecord | None) -> _Sources:
    if operation is None:
        return ()
    if not isinstance(origin := operation.origin, CodeRunOperationOrigin):
        return _known(state, operation.run_id)
    return next(
        (
            _code(state, record.code_run_id)
            for record in reversed(state.code_runs.records)
            if record.claim_id == origin.claim_message_id
        ),
        (),
    )


def _subscription(state: ContextState, subscription_id: SubscriptionId) -> _Sources:
    """The flags the subscription recorded, else those of the Run that registered it."""

    recorded = subscription_flags(state, subscription_id)
    if recorded is not None:
        return (recorded,)
    return _known(state, requesting_run(state, None, subscription_id))


def _work(state: ContextState, work_item_id: WorkItemId) -> _Sources:
    """The latest Run that worked on an item, else the request that asked for it."""

    for record in reversed(state.code_runs.records):
        if work_item_id in record.work_item_ids:
            return _code(state, record.code_run_id)
    item = state.work.get(work_item_id)
    if item is None or item.delegation is None:
        return ()
    posted = message_by_id(state.communication, item.delegation.request_message_id)
    return () if posted is None else _message(state, posted)


def _author(state: ContextState, message_id: MessageId) -> RunId | None:
    """The historical request identity, when the author has one."""

    return next(iter(_runs(_author_sources(state, message_id))), None)


def _author_sources(state: ContextState, message_id: MessageId) -> _Sources:
    """The request authority of one of this Agent's messages."""

    posted = message_by_id(state.communication, message_id)
    if posted is not None:
        if posted.sender_endpoint_id != context_endpoint_id(state.record.context_id):
            return ()
        if posted.code_run_id is not None:
            return _code(state, CodeRunId(posted.code_run_id))
        if isinstance(posted.content, InteractionRequestContent):
            return _known(state, posted.content.run_id)
        return _known(state, None if posted.origin is None else posted.origin.run_id)
    delegation = next(
        (item for item in state.delegations if item.request_message_id == message_id),
        None,
    )
    if delegation is not None:
        return _code(state, delegation.code_run_id)
    # The receiver alone keeps a message sent to an Agent below; the call that
    # sent it names it in its result.
    return next(
        (
            sources
            for operation in reversed(state.operations.operations)
            if operation.result is not None
            and isinstance(value := operation.result.value, dict)
            and value.get("message_id") == str(message_id)
            and (sources := _call(state, operation))
        ),
        (),
    )


def _posted_here(state: ContextState, message_id: MessageId) -> _Sources:
    sources = _author_sources(state, message_id)
    posted = message_by_id(state.communication, message_id)
    if posted is not None and posted.code_run_id is not None:
        record = state.code_runs.record(CodeRunId(posted.code_run_id))
        if record is not None and record.limit is not None:
            author = next(iter(_runs(sources)), None)
            if author is None:
                return (*(sources or (_OWN,)), record.limit.flags)
            if _run_epoch(state, author) == state.record.permission_goal_epoch:
                return (*sources, record.limit.flags)
    return sources


def _handle(state: ContextState, entry: InboxEntry) -> _Sources:
    ready = decode_handle_ready(entry.body, schema_version=entry.schema_version)
    return _call(state, state.operations.get(ready.operation_id))


def _plugin_fact(state: ContextState, entry: InboxEntry) -> _Sources:
    """A call's end, or a Plugin's Message: the call it names, if it names one."""

    payload = entry.body
    if not isinstance(payload, dict) or payload.get("operation_id") is None:
        return ()
    return _call(state, state.operations.get(OperationId(str(payload["operation_id"]))))


def _delegated(state: ContextState, delegation_id: MessageId) -> _Sources:
    delegation = state.delegation(delegation_id)
    return () if delegation is None else _code(state, delegation.code_run_id)


# Where each input that is no message takes its flags. None states that the
# fact belongs to no work: it is read like an input that names no source.
INPUT_FLAGS: Mapping[
    MessageName, Callable[[ContextState, InboxEntry], _Sources] | None
] = {
    CONTEXT_METADATA_CHANGED: lambda _state, _entry: (_OWN,),
    CODE_RUN_SETTLED: lambda state, entry: _code(
        state, CodeRunSettlement.model_validate(entry.body).claim.code_run_id
    ),
    CODE_RUN_STILL_RUNNING: lambda state, entry: _code(
        state, CodeRunStillRunning.model_validate(entry.body).code_run_id
    ),
    INFERENCE_CONTEXT_FULL: _inference_full_source,
    WORK_IDLE_REMINDED: _idle_source,
    WORK_CANCEL_REQUESTED: lambda state, entry: _work(
        state, WorkCancelRequested.model_validate(entry.body).work_item_id
    ),
    DELEGATION_SETTLED: lambda state, entry: _delegated(
        state, DelegationSettled.model_validate(entry.body).delegation_id
    ),
    DELEGATION_OWNER_LOST: lambda state, entry: _delegated(
        state, DelegationOwnerLost.model_validate(entry.body).delegation_id
    ),
    EVENT_FIRED: lambda state, entry: _subscription(
        state, EventFired.model_validate(entry.body).subscription_id
    ),
    EVENT_TIMER_MISSED: lambda state, entry: _subscription(
        state, EventTimerMissed.model_validate(entry.body).subscription_id
    ),
    HANDLE_READY: _handle,
    **dict.fromkeys(CALL_END_MESSAGE_NAMES, _plugin_fact),
    CONTEXT_RESULT_DELIVERED: _plugin_fact,
    DELIVERY_SUCCEEDED: lambda state, entry: _posted_here(
        state, DeliverySucceeded.model_validate(entry.body).message_id
    ),
    DELIVERY_ABANDONED: lambda state, entry: _posted_here(
        state, DeliveryAbandoned.model_validate(entry.body).message_id
    ),
    RUN_SKILL_ACTIVATED: lambda state, entry: _known(
        state, RunSkillActivated.model_validate(entry.body).run_id
    ),
    RUN_SKILL_DEACTIVATED: lambda state, entry: _known(
        state, RunSkillDeactivated.model_validate(entry.body).run_id
    ),
    STEP_REPORT: lambda state, entry: _known(
        state, StepReport.model_validate(entry.body).run_id
    ),
    # The health of a connection or of the file watch, which many requests use.
    **dict.fromkeys(SOURCE_FAILURE_MESSAGE_NAMES),
}


__all__ = [
    "INPUT_FLAGS",
    "carried_flags",
    "configurations_read_for_flags",
    "posted_flags",
    "posting_request",
]
