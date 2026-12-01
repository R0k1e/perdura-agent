"""Which pending deliveries a Run can still be given.

Scenarios: WAIT-STALE-002, WAIT-STALE-003, WAIT-STALE-005,
CONSUMED-READY-IS-NOT-DELIVERED / UNREAD-READY-STILL-WAKES, and
A-RESULT-IS-DELIVERED-ONCE.

Each case is a relation between two readings of the same state: the wait a
pending line names, and the wait the WorkItem it names now holds. The rule is
read through the production `deliverable_pending` boundary.
"""

from __future__ import annotations

import pytest
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    OTHER_RUN_ID,
    OTHER_STEP_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
    state_with_prior_run,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.abi.plugin.tool_result import PluginToolResultPayload
from perdura.abi.tool.handle_ready import (
    BrowserWaitIdentity,
    BrowserWaitKind,
    HandlePublicIdentity,
    HandleReady,
    McpCallIdentity,
    ShellInvocationIdentity,
)
from perdura.kernel.communication.messages import (
    MESSAGE_POSTED_DECODABLE_VERSIONS,
    MessagePosted,
    decode_message_posted,
)
from perdura.kernel.communication.models import (
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    ContextChanged,
    ContextChangeLine,
    ContextMetadataChangeLine,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.wait import DeadlineWorkWait
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.inbox_projection import (
    deliverable_pending,
    deliverable_wake_message_ids,
    message_is_inbox_eligible,
)
from perdura.primitive.identities import (
    ChannelId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
    WorkItemId,
)
from pydantic import JsonValue

_OWNER = RUN_ID
_ITEM = WorkItemId("work-deliverable-item")
_GOAL = "Watch the queue drain"
_FIRST = MessageId("registration-first")
_SECOND = MessageId("registration-second")

# The aggregate that defines the raw phase views and the reservation path that
# moves them; everything else reads deliverability instead.


def _work(held: MessageId | None) -> WorkState:
    registration = (
        None
        if held is None
        else WorkWaitRegistration(
            run_id=RUN_ID,
            registration_id=held,
            registration_position=LogPosition(1),
            wait=DeadlineWorkWait(due_at=OccurredAt(9.0)),
        )
    )
    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=_ITEM,
                context_id=CONTEXT_ID,
                goal=_GOAL,
                phase=WorkPhase.ACTIVE,
                origin=WorkItemOrigin.AGENT,
                active_wait=registration,
            ),
        )
    )


def _change(lines: tuple[ContextChangeLine, ...], *, message_id: str) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=CONTEXT_CHANGED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:deliverable"),
            ),
            at=OccurredAt(3.0),
        ),
        data=ContextChanged(lines=lines),
    )


def _wait_line(
    transition: WorkChangeTransition,
    *,
    registration_id: MessageId | None,
) -> WorkChangeLine:
    return WorkChangeLine(
        transition=transition,
        goal=_GOAL,
        owner_context_id=CONTEXT_ID,
        work_item_id=None if registration_id is None else _ITEM,
        registration_id=registration_id,
    )


def _state(messages: tuple[Message, ...], *, held: MessageId | None) -> ContextState:
    initial = state_with_active_step()
    return initial.model_copy(
        update={
            "inbox": RunInboxState(
                frames=tuple(
                    RunInboxFrame(
                        message_id=message.meta.id,
                        schema_version=SchemaVersion(1),
                        meta=message.meta,
                        payload=message.data.model_dump(mode="json"),
                    )
                    for message in messages
                ),
                deliveries=tuple(
                    RunInboxDelivery(
                        run_id=RUN_ID,
                        message_id=message.meta.id,
                        position=LogPosition(position),
                    )
                    for position, message in enumerate(messages, start=1)
                ),
            ),
            "work": _work(held),
        }
    )


@pytest.mark.parametrize(
    ("transition", "held", "deliverable"),
    [
        (WorkChangeTransition.WAIT_RESOLVED, None, True),
        (WorkChangeTransition.WAIT_RESOLVED, _FIRST, True),
        (WorkChangeTransition.WAIT_RESOLVED, _SECOND, False),
        (WorkChangeTransition.WAIT_DEADLINE_NOTICED, None, False),
        (WorkChangeTransition.WAIT_DEADLINE_NOTICED, _FIRST, True),
        (WorkChangeTransition.WAIT_DEADLINE_NOTICED, _SECOND, False),
    ],
)
def test_a_wait_outcome_is_deliverable_against_the_wait_its_item_holds(
    transition: WorkChangeTransition,
    held: MessageId | None,
    deliverable: bool,
) -> None:
    """WAIT-STALE-003: the whole rule, as a relation over the two readings.

    A resolution is about a wait that is over, so it survives its WorkItem
    holding nothing at all; a deadline notice is about a registration that is
    still standing, so it needs that exact one to still be held.
    """

    change = _change(
        (_wait_line(transition, registration_id=_FIRST),),
        message_id="job-changed-wait-outcome",
    )
    state = _state((change,), held=held)

    selected = deliverable_pending(state, state.run(RUN_ID))

    assert bool(selected) is deliverable
    assert deliverable_wake_message_ids(
        state, state.run(RUN_ID), context_message_registry()
    ) == tuple(delivery.message_id for delivery in selected)


def test_a_line_that_names_no_wait_is_deliverable_whatever_is_held() -> None:
    """WAIT-STALE-005: a line recorded before the identities reads as it did."""

    change = _change(
        (_wait_line(WorkChangeTransition.WAIT_DEADLINE_NOTICED, registration_id=None),),
        message_id="job-changed-nameless-wait",
    )

    for held in (None, _FIRST, _SECOND):
        state = _state((change,), held=held)
        assert deliverable_pending(state, state.run(RUN_ID)) == state.inbox.pending(
            RUN_ID
        )


def test_a_delivery_is_dropped_only_when_every_line_it_carries_is_stale() -> None:
    """A fact the Run still has another reason to read is delivered whole."""

    only_stale = _change(
        (_wait_line(WorkChangeTransition.WAIT_RESOLVED, registration_id=_FIRST),),
        message_id="job-changed-only-stale",
    )
    another_line = _change(
        (ContextMetadataChangeLine(),),
        message_id="job-changed-other-line",
    )
    state = _state((only_stale, another_line), held=_SECOND)

    selected = deliverable_pending(state, state.run(RUN_ID))

    assert [delivery.message_id for delivery in selected] == [another_line.meta.id]


# A readiness is news until its owner's code has read that result
# (CONSUMED-READY-IS-NOT-DELIVERED,
# UNREAD-READY-STILL-WAKES). The rule reads the recorded read, never the kind,
# so each case runs for three Handle kinds.

_READY_OPERATION = OperationId("handle-op-1")
_READ_STEP = STEP_ID

_READY_IDENTITIES: tuple[HandlePublicIdentity, ...] = (
    ShellInvocationIdentity(
        invocation_id="invocation-1", session_id="session-1", command=("true",)
    ),
    McpCallIdentity(
        call_id="call-1",
        session_id="session-1",
        server_name="toolmaze",
        tool_name="get_flight_info",
    ),
    BrowserWaitIdentity(
        wait_id="wait-1",
        browser_id="browser-1",
        page_id="page-1",
        wait_kind=BrowserWaitKind.PAGE_LOAD,
        state="load",
    ),
)


def _ready_message(
    identity: HandlePublicIdentity,
    *,
    status: OperationOutcome = OperationOutcome.SUCCEEDED,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("ready-1"),
            name=HANDLE_READY,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:deliverable"),
            ),
            at=OccurredAt(3.0),
        ),
        data=HandleReady(
            operation_id=_READY_OPERATION,
            context_id=CONTEXT_ID,
            owner_run_id=_OWNER,
            identity=identity,
            operation="handle.operation",
            status=status,
        ),
    )


def _result_read(
    *,
    run_id: RunId = _OWNER,
    returned: JsonValue | None,
    settled: bool = True,
) -> OperationRecord:
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"read-{run_id}-{returned!r}-{settled}"),
        context_id=CONTEXT_ID,
        run_id=run_id,
        origin=StepOperationOrigin(
            step_id=_READ_STEP if run_id == RUN_ID else OTHER_STEP_ID
        ),
        request=SyscallRequest(
            name=SyscallName(OperationOperation.RESULT_READ.value),
            result_authority=MessageAuthority.RUNTIME,
            tool_name=None,
            invocation_key=None,
            arguments={"operation_id": str(_READY_OPERATION), "settle_seconds": 1},
        ),
        request_message_id=MessageId("read-requested"),
        deadline_at=OccurredAt(30.0),
        requested_at=OccurredAt(2.0),
        phase=OperationPhase.SETTLED if settled else OperationPhase.EXECUTING,
        outcome=OperationOutcome.SUCCEEDED if settled else None,
        terminal_message_id=MessageId("read-terminal") if settled else None,
        terminal_at=OccurredAt(2.5) if settled else None,
        result=SyscallResult(value=returned) if settled else None,
    )


_RETURNED_VALUE: JsonValue = {"kind": "succeeded", "result": {"value": "ok"}}
_RAISED_FAILURE: JsonValue = {
    "kind": "failed",
    "error": {"category": "external", "code": "failed", "summary": "boom"},
}


def _ready_state(message: Message, *reads: OperationRecord) -> ContextState:
    state = _state((message,), held=None)
    return state.model_copy(update={"operations": OperationState(operations=reads)})


@pytest.mark.parametrize("identity", _READY_IDENTITIES)
@pytest.mark.parametrize(
    ("reads", "news"),
    [
        ((), True),
        ((_result_read(returned=None),), True),
        ((_result_read(returned=_RETURNED_VALUE, settled=False),), True),
        (
            (_result_read(run_id=OTHER_RUN_ID, returned=_RETURNED_VALUE),),
            False,
        ),
        ((_result_read(returned=_RETURNED_VALUE),), False),
        ((_result_read(returned=_RAISED_FAILURE),), False),
        ((_result_read(returned=None), _result_read(returned=_RETURNED_VALUE)), False),
    ],
)
def test_a_readiness_is_news_until_its_context_read_that_result(
    identity: HandlePublicIdentity,
    reads: tuple[OperationRecord, ...],
    news: bool,
) -> None:
    message = _ready_message(identity)
    state = _ready_state(message, *reads)

    deliverable_ids = tuple(
        delivery.message_id
        for delivery in deliverable_pending(state, state.run(RUN_ID))
    )

    assert (message.meta.id in deliverable_ids) is news
    assert (
        deliverable_wake_message_ids(
            state, state.run(RUN_ID), context_message_registry()
        )
        == deliverable_ids
    )


@pytest.mark.parametrize("identity", _READY_IDENTITIES)
def test_a_readiness_is_admitted_while_its_step_still_runs(
    identity: HandlePublicIdentity,
) -> None:
    """No readiness is withheld at commit on the guess that a read will follow."""

    message = _ready_message(identity)
    state = state_with_active_step()

    assert message_is_inbox_eligible(
        state,
        state.run(RUN_ID),
        SchemaVersion(1),
        message,
        context_message_registry(),
    )


# A result is delivered once (A-RESULT-IS-DELIVERED-ONCE): a successful read's tool
# result is no news once its Run was given that result, as the readiness or as the
# answered interaction's reply. The read is linked to the result by the syscall its own
# invocation made, never by comparing values.

_READ_INVOCATION = "invocation-get-1"
_READ_CALL = OperationId("read-call-1")
_REQUEST_MESSAGE = MessageId("interaction-request-1")


def _tool_result_message(*, error: bool = False) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("read-row-1"),
            name=parse_message_name("plugin.tool-shell.tool_result"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:deliverable"),
            ),
            at=OccurredAt(4.0),
        ),
        data=PluginToolResultPayload(
            operation_id=_READ_CALL,
            tool_name="shell.invocation.get",
            result=None if error else SyscallResult(value={"exit_code": 0}),
            error=(
                SyscallError(
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("failed"),
                    developer=DeveloperDiagnostic(summary="boom"),
                    agent_sentence="boom",
                    details={},
                )
                if error
                else None
            ),
        ),
    )


def _answer_message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("interaction-answer-1"),
            name=MESSAGE_POSTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:deliverable"),
            ),
            at=OccurredAt(3.0),
            reply_to=_REQUEST_MESSAGE,
        ),
        data=MessagePosted(
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=context_endpoint_id("another-context"),
            content=InteractionResponseContent(
                kind=MessageContentKind.INTERACTION_RESPONSE,
                response=ConfirmationResponse(
                    intent=InteractionIntent.CONFIRMATION, confirmed=True
                ),
            ),
            attachments=(),
            origin=None,
        ),
    )


def _read_records(read_name: str, arguments: JsonValue) -> tuple[OperationRecord, ...]:
    def record(
        operation_id: OperationId, name: str, args: JsonValue
    ) -> OperationRecord:
        return OperationRecord(
            host_handle_source_operation_id=None,
            operation_id=operation_id,
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            origin=StepOperationOrigin(step_id=_READ_STEP),
            request=SyscallRequest(
                name=SyscallName(name),
                result_authority=MessageAuthority.RUNTIME,
                tool_name="shell.invocation.get",
                invocation_key=_READ_INVOCATION,
                arguments=args,
            ),
            request_message_id=MessageId(f"{operation_id}-requested"),
            deadline_at=OccurredAt(30.0),
            requested_at=OccurredAt(2.0),
            phase=OperationPhase.SETTLED,
            outcome=OperationOutcome.SUCCEEDED,
            terminal_message_id=MessageId(f"{operation_id}-terminal"),
            terminal_at=OccurredAt(2.5),
            result=SyscallResult(value=_RETURNED_VALUE),
        )

    return (
        record(OperationId("the-read-syscall"), read_name, arguments),
        record(_READ_CALL, "tool.result", {}),
    )


_FRAME_VERSION = SchemaVersion(1)


def _delivered_state(
    given: Message,
    *,
    given_phase: RunInboxDeliveryPhase,
    given_to: RunId = _OWNER,
    read: Message,
    records: tuple[OperationRecord, ...],
    given_schema_version: SchemaVersion = _FRAME_VERSION,
) -> ContextState:
    frames = tuple(
        RunInboxFrame(
            message_id=message.meta.id,
            schema_version=schema_version,
            meta=message.meta,
            payload=message.data.model_dump(mode="json"),
        )
        for message, schema_version in (
            (given, given_schema_version),
            (read, _FRAME_VERSION),
        )
    )
    return state_with_prior_run().model_copy(
        update={
            "inbox": RunInboxState(
                frames=frames,
                deliveries=(
                    RunInboxDelivery(
                        run_id=given_to,
                        message_id=given.meta.id,
                        position=LogPosition(1),
                        phase=given_phase,
                        reserved_by_step_id=(
                            (_READ_STEP if given_to == RUN_ID else OTHER_STEP_ID)
                            if given_phase is RunInboxDeliveryPhase.RESERVED
                            else None
                        ),
                    ),
                    RunInboxDelivery(
                        run_id=_OWNER,
                        message_id=read.meta.id,
                        position=LogPosition(2),
                    ),
                ),
            ),
            "operations": OperationState(operations=records),
        }
    )


_READINESS_READ = (
    OperationOperation.RESULT_READ.value,
    {"operation_id": str(_READY_OPERATION), "settle_seconds": 1},
)
_ANSWER_READ = (
    "communication.interaction_get",
    {
        "request_message_id": str(_REQUEST_MESSAGE),
        "interaction_intent": "confirmation",
    },
)


@pytest.mark.parametrize(
    ("given_phase", "given_to", "error", "news"),
    [
        (RunInboxDeliveryPhase.RESERVED, _OWNER, False, False),
        (RunInboxDeliveryPhase.CONSUMED, _OWNER, False, False),
        (RunInboxDeliveryPhase.PENDING, _OWNER, False, True),
        (RunInboxDeliveryPhase.CONSUMED, OTHER_RUN_ID, False, True),
        (RunInboxDeliveryPhase.CONSUMED, _OWNER, True, True),
    ],
)
@pytest.mark.parametrize("delivery", ["readiness", "answer"])
def test_a_read_is_news_until_its_task_was_given_that_result(
    given_phase: RunInboxDeliveryPhase,
    given_to: RunId,
    error: bool,
    news: bool,
    delivery: str,
) -> None:
    given = (
        _ready_message(_READY_IDENTITIES[0])
        if delivery == "readiness"
        else _answer_message()
    )
    read_name, arguments = _READINESS_READ if delivery == "readiness" else _ANSWER_READ
    read = _tool_result_message(error=error)
    state = _delivered_state(
        given,
        given_phase=given_phase,
        given_to=given_to,
        read=read,
        records=_read_records(read_name, arguments),
    )

    deliverable_ids = tuple(
        pending.message_id for pending in deliverable_pending(state, state.run(RUN_ID))
    )

    assert (read.meta.id in deliverable_ids) is news


@pytest.mark.parametrize(
    "posted_version", sorted(MESSAGE_POSTED_DECODABLE_VERSIONS, key=int)
)
def test_an_answer_counts_as_given_whichever_version_posted_it(
    posted_version: SchemaVersion,
) -> None:
    read_name, arguments = _ANSWER_READ
    read = _tool_result_message(error=False)
    state = _delivered_state(
        _answer_message(),
        given_phase=RunInboxDeliveryPhase.CONSUMED,
        read=read,
        records=_read_records(read_name, arguments),
        given_schema_version=posted_version,
    )

    deliverable_ids = tuple(
        pending.message_id for pending in deliverable_pending(state, state.run(RUN_ID))
    )

    payload = _answer_message().data.model_dump(mode="json")
    decoded = decode_message_posted(payload, schema_version=posted_version)
    assert isinstance(decoded.content, InteractionResponseContent)
    assert decoded.content.response == _answer_message().data.content.response
    assert read.meta.id not in deliverable_ids
