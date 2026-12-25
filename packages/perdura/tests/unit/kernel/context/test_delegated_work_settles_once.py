"""Delegated work reaches its owner once, and its end reaches the delegator once."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION,
    CONVERSATION_ROWS,
    agent_endpoint,
    channel_rows,
    code_call,
    code_claim,
    endpoint_row,
)
from helpers.row_commands import commit, refuse
from helpers.work_rows import held_item, queued_inference, resource, work_item
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.run_owned_operations import WorkCancellationOutcome
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.json import JsonObject
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.context.code_run_state import (
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import (
    AWAIT_WORK_COMPLETION,
    RECEIVE_DELEGATION,
    RECORD_DELEGATION,
    REMIND_IDLE_WORK,
    REPORT_OWNER_LOST,
    REPORT_OWNER_STOPPED,
    REQUEST_WORK_CANCEL,
    SETTLE_DELEGATION,
    DelegationOutcome,
    DelegationOwnerLost,
    DelegationOwnerStopped,
    DelegationSent,
    DelegationSettled,
    ReceiveDelegation,
    RecordDelegation,
    RemindIdleWork,
    ReportOwnerLost,
    ReportOwnerStopped,
    RequestWorkCancel,
    SettleDelegation,
    WorkCancelRequested,
    WorkIdleReminded,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    DELEGATION,
    INPUT,
    MESSAGE,
    SECTION_ENTRY,
    ContextTransaction,
)
from perdura.kernel.context.work import delegation_rows
from perdura.kernel.context.work.delegation_rows import DELEGATION_COMMANDS
from perdura.kernel.context.work.handle_rows import delegation_end
from perdura.kernel.context.work.records import (
    WorkDelegation,
    WorkParentRef,
    WorkPhase,
    WorkWait,
    WorkWaitKind,
)
from perdura.kernel.context.work.state import WorkTransitionError
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.command_refusal import CommandDecisionRefused
from perdura.kernel.messaging.row_commands import row_command
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)

_OTHER = ContextId("context-2")
_DELEGATION = MessageId("delegation")
_FROM_PARENT = parent_context_channel_id(CONTEXT, _OTHER)


def _sent(name: str = "delegation", *, parent: str | None = None) -> RecordDelegation:
    return RecordDelegation(
        sent=DelegationSent(
            delegation_id=MessageId(name),
            delegator_context_id=CONTEXT,
            receiver_context_id=_OTHER,
            work_item_id=WorkItemId("theirs"),
            request_message_id=MessageId("request"),
            task="Read it",
            parent=None
            if parent is None
            else WorkParentRef(context_id=CONTEXT, work_item_id=WorkItemId(parent)),
        ),
        occurred_at=OccurredAt(2.0),
        source=SOURCE,
    )


def _receives(delegator: ContextId | None = _OTHER, **fields: object):
    return ReceiveDelegation.model_validate(
        {
            "receiver_context_id": CONTEXT,
            "delegation_id": _DELEGATION,
            "delegator_context_id": delegator,
            "work_item_id": WorkItemId("mine"),
            "request_message_id": MessageId("request"),
            "task": "Read it",
            "created_message_id": MessageId("created"),
            "started_message_id": MessageId("started"),
            "occurred_at": OccurredAt(2.0),
            **fields,
        }
    )


def _settles(
    message: str,
    *,
    terminal: str = "ended",
    delegation: str = "delegation",
    item: str = "theirs",
) -> SettleDelegation:
    return SettleDelegation(
        settled=DelegationSettled(
            delegation_id=MessageId(delegation),
            receiver_context_id=_OTHER,
            work_item_id=WorkItemId(item),
            outcome=DelegationOutcome(
                terminal_message_id=MessageId(terminal), phase=WorkPhase.COMPLETED
            ),
        ),
        message_id=MessageId(message),
        occurred_at=OccurredAt(3.0),
        source=SOURCE,
    )


async def _inputs(store: ContextStore) -> tuple[InboxEntry, ...]:
    return await store.read(lambda rows: rows.all(INPUT))


async def _receiver(path: Path, *rows: object) -> ContextStore:
    """An Agent whose parent delegates to it."""

    store = await open_context_store(
        path,
        *CONVERSATION_ROWS,
        endpoint_row(agent_endpoint(_OTHER)),
        *channel_rows(_FROM_PARENT, AGENT, context_endpoint_id(_OTHER)),
        *rows,
    )
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={"parent_context_id": _OTHER, "layer": AgentRole.WORKSPACE}
            )
        )
    )
    return store


async def test_a_delegation_is_recorded_before_it_is_sent(tmp_path: Path) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        work_item("plan"),
        work_item("done", phase=WorkPhase.COMPLETED),
    )

    facts = await commit(
        store,
        DELEGATION_COMMANDS,
        RECORD_DELEGATION,
        _sent(parent="plan"),
        command_id="record",
    )

    assert facts == ("work.delegated",)
    record = await store.read(lambda rows: rows.get(DELEGATION, "delegation"))
    assert record is not None
    assert (record.receiver_context_id, record.outcome) == (_OTHER, None)
    for data, match in (
        (_sent(), "already recorded"),
        (_sent("second", parent="done"), "parent must be an open WorkItem"),
        (_sent("third", parent="absent"), "parent must be an open WorkItem"),
    ):
        await refuse(
            store,
            DELEGATION_COMMANDS,
            RECORD_DELEGATION,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    await refuse(
        store,
        DELEGATION_COMMANDS,
        RECORD_DELEGATION,
        _sent("late"),
        error=ContextCommandRefused,
        match="A closed Agent cannot delegate",
    )
    await store.log.close()


async def test_the_owner_takes_the_request_and_its_item_together(
    tmp_path: Path,
) -> None:
    record = resource("file", body="text")
    store = await _receiver(tmp_path / "domain.db", record)
    data = _receives(
        attachments=(ResourceAttachment(resource_id=record.resource_id, name="a.md"),),
        inputs={"depth": 2},
        request_flags=RequestFlags(),
    )
    before = await store.everything()

    class Died(BaseException):
        pass

    def dies(tx: ContextTransaction, command: ReceiveDelegation) -> None:
        delegation_rows.receive_delegation(tx, command)
        raise Died

    with pytest.raises(Died):
        await store.run(
            {RECEIVE_DELEGATION: row_command(ReceiveDelegation, dies)},
            RECEIVE_DELEGATION,
            data,
            command_id="receive",
        )
    assert await store.everything() == before

    facts = await commit(
        store, DELEGATION_COMMANDS, RECEIVE_DELEGATION, data, command_id="receive"
    )

    assert facts == (
        "work.created",
        "work.started",
        "context.changed",
        "communication.message_posted",
    )
    item = await held_item(store, "mine")
    assert item.phase is WorkPhase.ACTIVE
    assert item.delegation is not None
    assert item.delegation.inputs == {"depth": 2}
    assert [(ref.message_id, ref.channel_id) for ref in item.refs] == [
        ("request", _FROM_PARENT)
    ]
    posted = await store.read(lambda rows: rows.get(MESSAGE, "request"))
    assert posted is not None
    assert posted.sender_endpoint_id == context_endpoint_id(_OTHER)
    (entry,) = await _inputs(store)
    assert (entry.message_id, entry.claimed_by) == ("request", None)
    assert await store.read(lambda rows: len(rows.all(SECTION_ENTRY))) == 1

    await refuse(
        store,
        DELEGATION_COMMANDS,
        RECEIVE_DELEGATION,
        _receives(request_message_id=MessageId("other")),
        error=WorkTransitionError,
        match="WorkItem already exists",
    )
    await store.log.close()


async def test_only_the_agent_above_or_an_operator_delegates(tmp_path: Path) -> None:
    store = await _receiver(tmp_path / "domain.db")
    absent = ResourceAttachment(
        resource_id=resource("absent", body="x").resource_id, name="x"
    )

    for data, error, match in (
        (
            _receives(ContextId("context-3")),
            ContextCommandRefused,
            "only to the Agents directly below it",
        ),
        (
            _receives(receiver_context_id=ContextId("context-3")),
            ContextCommandRefused,
            "another Context",
        ),
        (
            _receives(attachments=(absent,)),
            CommandDecisionRefused,
            "Resource is not registered",
        ),
    ):
        await refuse(
            store,
            DELEGATION_COMMANDS,
            RECEIVE_DELEGATION,
            data,
            error=error,
            match=match,
        )
    await commit(
        store,
        DELEGATION_COMMANDS,
        RECEIVE_DELEGATION,
        _receives(None),
        command_id="operator",
    )
    assert (await held_item(store, "mine")).refs[0].channel_id == CONVERSATION
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    await refuse(
        store,
        DELEGATION_COMMANDS,
        RECEIVE_DELEGATION,
        _receives(work_item_id=WorkItemId("late")),
        error=ContextCommandRefused,
        match="The receiving Agent is not open",
    )
    await store.log.close()


async def test_an_end_is_delivered_once_and_again_after_a_reopening(
    tmp_path: Path,
) -> None:
    waits = WorkWait(kind=WorkWaitKind.WORK_ITEM, target_id="theirs")
    store = await open_context_store(
        tmp_path / "domain.db", work_item("plan", waiting_for=waits)
    )
    await store.run(
        DELEGATION_COMMANDS, RECORD_DELEGATION, _sent(), command_id="record"
    )

    facts = await commit(
        store,
        DELEGATION_COMMANDS,
        SETTLE_DELEGATION,
        _settles("settled"),
        command_id="settle",
    )

    assert facts == ("work.delegation_settled",)
    assert (await held_item(store, "plan")).waiting_for is None
    assert [entry.message_id for entry in await _inputs(store)] == ["settled"]

    # The same end is refused under any other command id.
    for data, match in (
        (_settles("repeated"), "This outcome is already recorded"),
        (_settles("x", delegation="other"), "did not make that delegation"),
        (_settles("y", item="another"), "belongs to another delegation"),
    ):
        await refuse(
            store,
            DELEGATION_COMMANDS,
            SETTLE_DELEGATION,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await commit(
        store,
        DELEGATION_COMMANDS,
        SETTLE_DELEGATION,
        _settles("settled-2", terminal="ended-2"),
        command_id="settle-2",
    )
    assert [entry.message_id for entry in await _inputs(store)] == [
        "settled",
        "settled-2",
    ]
    await store.log.close()


async def test_code_that_awaits_the_work_takes_its_end(tmp_path: Path) -> None:
    call = code_call(
        "wait", AWAIT_WORK_COMPLETION, {"context_id": _OTHER, "work_item_id": "theirs"}
    )
    store = await open_context_store(tmp_path / "domain.db", code_claim("wait"), call)
    await store.run(
        DELEGATION_COMMANDS, RECORD_DELEGATION, _sent(), command_id="record"
    )

    await store.run(
        DELEGATION_COMMANDS, SETTLE_DELEGATION, _settles("settled"), command_id="settle"
    )

    (entry,) = await _inputs(store)
    assert entry.claimed_by is not None
    assert (entry.claimed_by.kind, entry.claimed_by.consumer_id) == (
        InputClaimKind.CODE,
        "call-wait",
    )

    async def end_for(call_id: str) -> tuple[DelegationOutcome | None, JsonObject]:
        def ask(rows: ContextRows) -> tuple[DelegationOutcome | None, JsonObject]:
            record = rows.get(DELEGATION, str(_DELEGATION))
            assert record is not None
            return delegation_end(rows, record, OperationId(call_id))

        return await store.read(ask)

    first = _settles("settled").settled.outcome
    assert await end_for("call-wait") == (first, {"claimed_input": "settled"})
    # Another wait returns the same end, and with it the input it came in.
    assert await end_for("call-other") == (first, {"claimed_input": "settled"})

    # A second end does not change what the first wait answers.
    second = _settles("settled-2", terminal="ended-2")
    await store.run(
        DELEGATION_COMMANDS, SETTLE_DELEGATION, second, command_id="settle-2"
    )
    assert await end_for("call-wait") == (first, {"claimed_input": "settled"})
    assert (await end_for("call-other"))[0] == second.settled.outcome
    await store.log.close()


async def test_a_lost_owner_is_reported_once_and_ends_nothing(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    await store.run(
        DELEGATION_COMMANDS, RECORD_DELEGATION, _sent(), command_id="record"
    )

    def lost(delegation: str = "delegation") -> ReportOwnerLost:
        return ReportOwnerLost(
            lost=DelegationOwnerLost(
                delegation_id=MessageId(delegation),
                receiver_context_id=_OTHER,
                work_item_id=WorkItemId("theirs"),
                reason="It was closed",
            ),
            message_id=MessageId("lost"),
            occurred_at=OccurredAt(3.0),
            source=SOURCE,
        )

    await commit(
        store, DELEGATION_COMMANDS, REPORT_OWNER_LOST, lost(), command_id="lost"
    )

    assert [entry.message_id for entry in await _inputs(store)] == ["lost"]
    record = await store.read(lambda rows: rows.get(DELEGATION, "delegation"))
    assert record is not None and record.outcome is None
    for data, match in (
        (lost(), "This loss is already reported"),
        (lost("other"), "holds no such delegation now"),
    ):
        await refuse(
            store,
            DELEGATION_COMMANDS,
            REPORT_OWNER_LOST,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await store.log.close()


async def test_a_stopped_owner_is_reported_once_and_ends_nothing(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    await store.run(
        DELEGATION_COMMANDS, RECORD_DELEGATION, _sent(), command_id="record"
    )

    def stopped(delegation: str = "delegation") -> ReportOwnerStopped:
        return ReportOwnerStopped(
            stopped=DelegationOwnerStopped(
                delegation_id=MessageId(delegation),
                receiver_context_id=_OTHER,
                work_item_id=WorkItemId("theirs"),
                phase=WorkPhase.ACTIVE,
                after_inference_id=OperationId("reminded-turn"),
                last_reply="Half done.",
            ),
            message_id=MessageId("stopped"),
            occurred_at=OccurredAt(3.0),
            source=SOURCE,
        )

    await commit(
        store, DELEGATION_COMMANDS, REPORT_OWNER_STOPPED, stopped(), command_id="stop"
    )

    (entry,) = await _inputs(store)
    assert entry.message_id == "stopped" and not entry.claimed
    record = await store.read(lambda rows: rows.get(DELEGATION, "delegation"))
    assert record is not None and record.outcome is None
    for data, match in (
        (stopped(), "This stop is already reported"),
        (stopped("other"), "holds no such delegation now"),
    ):
        await refuse(
            store,
            DELEGATION_COMMANDS,
            REPORT_OWNER_STOPPED,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await store.log.close()


async def test_only_the_delegator_asks_the_owner_to_stop(tmp_path: Path) -> None:
    delegation = WorkDelegation(
        delegation_id=_DELEGATION,
        delegator_context_id=_OTHER,
        request_message_id=MessageId("request"),
    )
    store = await open_context_store(
        tmp_path / "domain.db",
        work_item("mine", delegation=delegation),
        work_item("own"),
        work_item(
            "ended",
            delegation=delegation.model_copy(
                update={"request_message_id": MessageId("request-2")}
            ),
            phase=WorkPhase.CANCELLED,
            cancellation_outcome=WorkCancellationOutcome.ABANDONED,
        ),
    )

    def asks(item: str, by: ContextId | None = _OTHER) -> RequestWorkCancel:
        return RequestWorkCancel(
            request=WorkCancelRequested(
                work_item_id=WorkItemId(item), requested_by_context_id=by
            ),
            message_id=MessageId(f"asks-{item}"),
            occurred_at=OccurredAt(3.0),
            source=SOURCE,
        )

    await commit(
        store, DELEGATION_COMMANDS, REQUEST_WORK_CANCEL, asks("mine"), command_id="ask"
    )

    assert [entry.message_id for entry in await _inputs(store)] == ["asks-mine"]
    assert (await held_item(store, "mine")).phase is WorkPhase.ACTIVE
    for data, match in (
        (asks("own"), "Only a delegated WorkItem"),
        (asks("mine", None), "Only the delegator asks"),
        (asks("ended"), "The WorkItem has already ended"),
    ):
        await refuse(
            store,
            DELEGATION_COMMANDS,
            REQUEST_WORK_CANCEL,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await store.log.close()


async def test_an_idle_agent_is_reminded_of_the_work_it_left_open(
    tmp_path: Path,
) -> None:
    ended = queued_inference("turn")
    store = await open_context_store(
        tmp_path / "domain.db",
        ended,
        work_item("plan"),
        work_item("done", phase=WorkPhase.COMPLETED),
    )

    def reminds(*items: str, after: str = "turn") -> RemindIdleWork:
        return RemindIdleWork(
            reminder=WorkIdleReminded(
                context_id=CONTEXT,
                after_inference_id=OperationId(after),
                open_work_item_ids=tuple(WorkItemId(item) for item in items),
            ),
            message_id=MessageId("reminded"),
            occurred_at=OccurredAt(4.0),
            source=SOURCE,
        )

    async def refused(data: RemindIdleWork, match: str) -> None:
        await refuse(
            store,
            DELEGATION_COMMANDS,
            REMIND_IDLE_WORK,
            data,
            error=ContextCommandRefused,
            match=match,
        )

    await refused(reminds("plan"), "belongs to another moment")
    await store.step(
        lambda tx: tx.put(
            ended.model_copy(
                update={
                    "lifecycle": InferenceLifecycle(
                        phase=InferencePhase.SUCCEEDED,
                        settled_at=OccurredAt(2.0),
                        terminal_message_id=MessageId("turn-ended"),
                    )
                }
            )
        )
    )
    await refused(reminds("plan", after="earlier"), "belongs to another moment")
    await refused(reminds("plan", "done"), "no longer open")

    await commit(
        store,
        DELEGATION_COMMANDS,
        REMIND_IDLE_WORK,
        reminds("plan"),
        command_id="remind",
    )
    assert [entry.message_id for entry in await _inputs(store)] == ["reminded"]
    await store.log.close()
