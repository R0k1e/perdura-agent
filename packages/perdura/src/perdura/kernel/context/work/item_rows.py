"""The Commands on WorkItems: create, reopen, update, complete, cancel.

A WorkItem is one row. Ending it writes, in one transaction, the row, the
versions of the files it delivers, the facts, and what waited for that end:
other items of this Context and its subscribers. The delegator of an item
reads the terminal fact and records it once, in its own store.
"""

from __future__ import annotations

from perdura.abi.execution.source_version import SourceRead
from perdura.abi.notice.message import Message
from perdura.abi.plugin.events import WorkItemEventPhase, WorkItemEventValue
from perdura.abi.result_reference import ResultVersionRef
from perdura.kernel.context.change import (
    ContextChanged,
    WorkChangeCause,
    WorkChangeLine,
    WorkChangeTransition,
    context_changed_messages,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.events.firing_rows import fire_for_work
from perdura.kernel.context.inference_commands import next_number
from perdura.kernel.context.rows import (
    MESSAGE,
    RESULT_PUBLICATION,
    RESULT_VERSION,
    WORK_ITEM,
    ContextTransaction,
)
from perdura.kernel.context.section_rows import request_for_changed_work
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_UPDATED,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCancelled,
    WorkCompleted,
    WorkCreated,
    WorkResultVersion,
    WorkStarted,
    WorkUpdated,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.publications import (
    RESULT_VERSION_PUBLISHED,
    PublishedResult,
    ResultPublication,
    StoredResultPublication,
    StoredResultVersion,
)
from perdura.kernel.context.work.records import (
    WORK_CANCELLATION_NOTE_CHARS,
    WorkCancellationOutcome,
    WorkCancellationReason,
    WorkItemDefinition,
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkResultHead,
    WorkReturn,
    WorkWaitKind,
)
from perdura.kernel.context.work.refusal_sentences import (
    failed_cancel_without_a_note_sentence,
    over_long_cancel_note_sentence,
    phase_refusal_sentence,
)
from perdura.kernel.context.work.returns import WorkReturnRefused, check_work_return
from perdura.kernel.context.work.runtime_message import message
from perdura.kernel.context.work.state import (
    WorkRefusal,
    WorkTransitionError,
    require_phase,
)
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.context.work.wait_rows import end_waits, wait_ended
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.resource.context_rows import registered_resource
from perdura.primitive.identities import CommandId, CommandName, MessageId, WorkItemId


def require_item(rows: RowReader, work_item_id: WorkItemId) -> WorkItemRecord:
    item = rows.get(WORK_ITEM, str(work_item_id))
    if item is None:
        raise KeyError(
            f"WorkState.require: WorkItem does not exist; work_item_id={work_item_id!r}"
        )
    return item


def commit_fact(
    tx: ContextTransaction, item: WorkItemRecord, fact: Message
) -> WorkItemRecord:
    """Append one fact of an item, and put the item with its clock moved on."""

    at, position = fact.meta.at, tx.append(fact)
    clock = item.clock.model_copy(update={"updated_at": at, "position": position})
    if not isinstance(fact.data, WorkUpdated):
        clock = clock.model_copy(update={"events": (*clock.events, at)})
    if isinstance(fact.data, WorkCreated):
        clock = clock.model_copy(update={"created_at": at})
    if isinstance(fact.data, (WorkCompleted, WorkCancelled)):
        clock = clock.model_copy(update={"terminal_at": at})
    stored = item.model_copy(update={"clock": clock})
    tx.put(stored)
    return stored


def commit_end(
    tx: ContextTransaction,
    item: WorkItemRecord,
    fact: Message,
    *,
    returned: WorkReturn | None = None,
    sources: tuple[SourceRead, ...] = (),
) -> WorkItemRecord:
    """Append the fact that ends an item, with the row of this end."""

    if not isinstance(fact.data, WorkCompleted | WorkCancelled):
        raise TypeError(f"This fact ends no WorkItem; name={fact.meta.name!r}")
    ended = commit_fact(
        tx,
        item.model_copy(
            update={
                "phase": WorkPhase.COMPLETED
                if isinstance(fact.data, WorkCompleted)
                else WorkPhase.CANCELLED,
                "waiting_for": None,
                "terminal_message_id": fact.meta.id,
            }
        ),
        fact,
    )
    tx.put(
        WorkTerminal.from_fact(
            context_id=ended.context_id,
            position=ended.clock.position,
            message_id=fact.meta.id,
            occurred_at=fact.meta.at,
            fact=fact.data,
            returned=returned,
            sources=sources,
        )
    )
    return ended


def new_item(
    tx: ContextTransaction, data: CreateWorkItem, refs: tuple[WorkRef, ...]
) -> tuple[WorkItemRecord, WorkCreated]:
    """A new item, active from here on, and what its first fact says."""

    if tx.get(WORK_ITEM, str(data.work_item_id)) is not None:
        raise WorkTransitionError(
            f"decide_create_work_item: WorkItem already exists; id={data.work_item_id!r}"
        )
    if len(data.initial_refs) != len(frozenset(data.initial_refs)):
        raise WorkTransitionError("initial WorkItem refs require unique MessageIds")
    delegation = data.delegation
    return (
        WorkItemRecord(
            work_item_id=data.work_item_id,
            context_id=data.context_id,
            goal=data.goal,
            done_when=data.done_when,
            origin=data.origin,
            delegation=delegation,
            refs=refs,
        ),
        WorkCreated(
            work_item=WorkItemDefinition(
                work_item_id=data.work_item_id,
                context_id=data.context_id,
                goal=data.goal if delegation is None else None,
                done_when=data.done_when,
                origin=data.origin,
                delegation_id=None if delegation is None else delegation.delegation_id,
            ),
            initial_refs=data.initial_refs,
        ),
    )


def create_work(tx: ContextTransaction, data: CreateWorkItem) -> None:
    if data.context_id != tx.context.context_id:
        raise ContextCommandRefused("The command names another Context")
    item, created = new_item(
        tx, data, tuple(_ref(tx, message_id) for message_id in data.initial_refs)
    )
    line = WorkChangeLine(
        transition=WorkChangeTransition.CREATED,
        owner_context_id=data.context_id,
        cause=WorkChangeCause.OWNER_CALL
        if data.origin is WorkItemOrigin.AGENT
        else WorkChangeCause.RUNTIME,
    )
    commit_fact(
        tx,
        item,
        message(
            WORK_CREATED,
            data.message_id,
            data.occurred_at,
            created.model_copy(
                update={"context_change": ContextChanged(lines=(line,))}
            ),
        ),
    )


def start_work(tx: ContextTransaction, data: StartWorkItem) -> None:
    """Reopen a completed item."""

    item = require_item(tx, data.work_item_id)
    require_phase(item, "start", call="reopen")
    commit_fact(
        tx,
        item.model_copy(
            update={"phase": WorkPhase.ACTIVE, "terminal_message_id": None}
        ),
        message(
            WORK_STARTED,
            data.message_id,
            data.occurred_at,
            WorkStarted(
                work_item_id=item.work_item_id,
                context_change=_owner_change(item, WorkChangeTransition.STARTED),
            ),
        ),
    )


def update_work(tx: ContextTransaction, data: UpdateWorkItem) -> None:
    item = require_item(tx, data.work_item_id)
    if item.phase.is_terminal:
        raise WorkRefusal(
            "cannot update a terminal WorkItem",
            agent_sentence=phase_refusal_sentence("update", item.goal, item.phase),
            phase=item.phase,
            trigger="update",
        )
    changes = {
        "goal": data.goal,
        "done_when": data.done_when,
        "waiting_for": data.waiting_for,
        "progress": data.progress,
    }
    updated = item.model_copy(
        update={name: value for name, value in changes.items() if value is not None}
    )
    wait = updated.waiting_for
    # A reply that came before the wait was declared is the caller's to see.
    if (
        wait is not None
        and wait.kind is not WorkWaitKind.MESSAGE
        and wait_ended(tx, wait)
    ):
        updated = updated.model_copy(update={"waiting_for": None})
    commit_fact(
        tx,
        updated,
        message(
            WORK_UPDATED,
            data.message_id,
            data.occurred_at,
            WorkUpdated.model_validate({"work_item_id": item.work_item_id, **changes}),
        ),
    )
    request_for_changed_work(tx, str(item.work_item_id), tx.facts[-1].meta)


def complete_work(tx: ContextTransaction, data: CompleteWorkItem) -> None:
    """Complete an open item with what it delivers.

    No model judges it: the phase and the declared shape of the returned value
    decide. `done_when` states the results the Agent wrote, not a condition.
    """

    item = require_completable(tx, data)
    publication = _publish(tx, data, data.title or item.goal) if data.files else None
    result = (
        None
        if data.result is None
        else WorkResultVersion(
            title=data.result.title,
            resources=data.result.resources,
            version=len(item.results) + 1,
            goal=item.goal,
            done_when=item.done_when,
        )
    )
    delivered = item
    if result is not None:
        head = WorkResultHead(
            version=result.version,
            message_id=data.message_id,
            title=result.title,
            completed_at=data.occurred_at,
            file_count=len(result.resources),
            files=tuple(resource.name for resource in result.resources),
        )
        delivered = item.model_copy(update={"results": (*item.results, head)})
    completed = commit_end(
        tx,
        delivered,
        message(
            WORK_COMPLETED,
            data.message_id,
            data.occurred_at,
            WorkCompleted(
                work_item_id=item.work_item_id,
                result=result,
                publication=publication,
                context_change=_owner_change(item, WorkChangeTransition.COMPLETED),
            ),
        ),
        returned=data.returned,
        sources=data.sources,
    )
    _tell_ended(
        tx,
        completed,
        tx.facts[-1],
        WorkItemEventPhase.COMPLETED,
        attachments=()
        if publication is None
        else tuple(f"result:{ref.version_id}" for ref in publication.refs),
    )


def cancel_work(tx: ContextTransaction, data: CancelWorkItem) -> None:
    """Cancel an open item, stating how the work ended."""

    item = require_item(tx, data.work_item_id)
    require_phase(item, "cancel", call="cancel")
    note = data.note
    if data.result is WorkCancellationOutcome.FAILED and (
        note is None or not note.strip()
    ):
        raise WorkRefusal(
            "decide_cancel_work_item: a failed cancel requires a note",
            agent_sentence=failed_cancel_without_a_note_sentence(
                item.goal, note_chars=WORK_CANCELLATION_NOTE_CHARS
            ),
        )
    if note is not None and len(note) > WORK_CANCELLATION_NOTE_CHARS:
        raise WorkRefusal(
            "decide_cancel_work_item: cancel note exceeds "
            f"WORK_CANCELLATION_NOTE_CHARS; length={len(note)} "
            f"bound={WORK_CANCELLATION_NOTE_CHARS}",
            agent_sentence=over_long_cancel_note_sentence(
                item.goal, note_chars=WORK_CANCELLATION_NOTE_CHARS
            ),
        )
    fact = message(
        WORK_CANCELLED,
        data.message_id,
        data.occurred_at,
        WorkCancelled(
            work_item_id=item.work_item_id,
            reason=data.reason,
            result=data.result,
            note=note,
        ),
    )
    cancelled = commit_end(tx, item, fact)
    line = _change_line(
        item,
        WorkChangeTransition.CANCELLED,
        WorkChangeCause.OWNER_CALL
        if data.reason is WorkCancellationReason.REQUESTED
        else WorkChangeCause.RUNTIME,
    )
    for changed in context_changed_messages((fact,), (line,)):
        tx.append(changed)
    _tell_ended(tx, cancelled, fact, WorkItemEventPhase.CANCELLED)


def _tell_ended(
    tx: ContextTransaction,
    item: WorkItemRecord,
    fact: Message,
    phase: WorkItemEventPhase,
    *,
    attachments: tuple[str, ...] = (),
) -> None:
    """End what waited for this item, and fire its subscribers once."""

    end_waits(tx, WorkWaitKind.WORK_ITEM, str(item.work_item_id))
    request_for_changed_work(tx, str(item.work_item_id), fact.meta)
    fire_for_work(
        tx,
        WorkItemEventValue(
            work_item_id=item.work_item_id,
            terminal_message_id=fact.meta.id,
            phase=phase,
            attachments=attachments,
            occurred_at=fact.meta.at,
        ),
    )


def _publish(
    tx: ContextTransaction, data: CompleteWorkItem, title: str
) -> ResultPublication:
    """Give each delivered file a version, and record the delivery.

    A path is one series over the whole Context. A file its item already
    delivered with the same bytes keeps its version.
    """

    refs: list[ResultVersionRef] = []
    files = {file.path: file for file in data.files}
    for index, file in enumerate(files.values()):
        digest = registered_resource(tx, file.resource.resource_id).digest
        page = RowPage(lookup=("path", file.path), limit=1, newest_first=True)
        stored = next((row for _, row in tx.page(RESULT_VERSION, page)), None)
        head = None if stored is None else stored.version
        if (
            stored is not None
            and head is not None
            and head.work_item_id == data.work_item_id
            and registered_resource(tx, head.file.resource.resource_id).digest == digest
        ):
            refs.append(head.ref)
            if title != stored.title:
                tx.put(stored.model_copy(update={"retitled": title}))
            continue
        if stored is not None:
            tx.put(stored.model_copy(update={"superseded": True}))
        version_id = derive_message_id(CommandId(f"result:{data.message_id}"), index)
        version = PublishedResult(
            ref=ResultVersionRef(
                context_id=tx.context.context_id,
                result_id=version_id if head is None else head.ref.result_id,
                version_id=version_id,
                version=1 if head is None else head.ref.version + 1,
                name=file.resource.name,
            ),
            file=file,
            occurred_at=data.occurred_at,
            run_id=None,
            title=title,
            work_item_id=data.work_item_id,
        )
        refs.append(version.ref)
        tx.put(
            StoredResultVersion(
                seq=next_number(tx, RESULT_VERSION, lambda row: row.seq),
                version=version,
            )
        )
        tx.append(
            message(RESULT_VERSION_PUBLISHED, version_id, data.occurred_at, version)
        )
    publication = ResultPublication(
        refs=tuple(refs), title=title, work_item_id=data.work_item_id
    )
    tx.put(
        StoredResultPublication(
            seq=next_number(tx, RESULT_PUBLICATION, lambda row: row.seq),
            publication=publication,
        )
    )
    return publication


def require_completable(rows: RowReader, data: CompleteWorkItem) -> WorkItemRecord:
    """The item, refused when it is not open or lacks what its delegator declared."""

    item = require_item(rows, data.work_item_id)
    require_phase(item, "complete", call="complete")
    returns = None if item.delegation is None else item.delegation.returns
    if data.returned is None:
        if returns is None:
            return item
        raise WorkRefusal(
            "completion lacks the declared result",
            agent_sentence=(
                "This WorkItem was delegated with returns=; pass result= to "
                "complete it. It stays active."
            ),
            phase=item.phase,
            trigger="complete",
        )
    try:
        check_work_return(data.returned.value, returns)
    except WorkReturnRefused as refusal:
        raise WorkRefusal(
            str(refusal),
            agent_sentence=f"{refusal} The WorkItem stays active.",
            phase=item.phase,
            trigger="complete",
        ) from None
    return item


def _ref(tx: ContextTransaction, message_id: MessageId) -> WorkRef:
    posted = tx.get(MESSAGE, str(message_id))
    return WorkRef(
        message_id=message_id, channel_id=None if posted is None else posted.channel_id
    )


def _change_line(
    item: WorkItemRecord, transition: WorkChangeTransition, cause: WorkChangeCause
) -> WorkChangeLine:
    return WorkChangeLine(
        transition=transition,
        owner_context_id=item.context_id,
        cause=cause,
    )


def _owner_change(
    item: WorkItemRecord, transition: WorkChangeTransition
) -> ContextChanged:
    return ContextChanged(
        lines=(_change_line(item, transition, WorkChangeCause.OWNER_CALL),)
    )


WORK_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    CREATE_WORK: row_command(CreateWorkItem, create_work),
    START_WORK: row_command(StartWorkItem, start_work),
    UPDATE_WORK: row_command(UpdateWorkItem, update_work),
    COMPLETE_WORK: row_command(CompleteWorkItem, complete_work),
    CANCEL_WORK: row_command(CancelWorkItem, cancel_work),
}


__all__ = [
    "WORK_COMMANDS",
    "cancel_work",
    "commit_end",
    "commit_fact",
    "complete_work",
    "create_work",
    "new_item",
    "require_completable",
    "require_item",
    "start_work",
    "update_work",
]
