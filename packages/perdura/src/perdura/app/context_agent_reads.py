"""What an Agent reads of the Contexts it may see: their list, history and search."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.search_plane import SearchPlane
from perdura.app.context_actor_access import (
    ContextAccessDenied,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import (
    ContextExecutionAccess,
    ContextExecutionMessages,
)
from perdura.app.context_history_records import (
    EndedCodeRun,
    UnreadableCodeRun,
    code_run_history_item,
    ended_code_run,
    ended_or_unreadable,
)
from perdura.app.context_search import ContextHistorySearch
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunFigures,
    CodeRunId,
)
from perdura.kernel.context.events.occurrences import EventOccurrence
from perdura.kernel.context.events.projections import occurrences
from perdura.kernel.context.events.released_commands import (
    command_end,
    released_command,
)
from perdura.kernel.context.observation_rows import (
    context_read_observation,
    with_recorded_result,
)
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    MESSAGE,
    NOTE,
    OPERATION,
    WORK_ITEM,
)
from perdura.kernel.context.scheduling.models import SubscriptionId
from perdura.kernel.context.submitted_code import code_of
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.context.work.end_rows import last_end
from perdura.kernel.inbox.claims import find_input
from perdura.kernel.inbox.said_rows import InputReader, what_input_says
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    WorkItemId,
)
from pydantic import TypeAdapter

_JSON = TypeAdapter(JsonObject)
# What a run is called that has not ended.
_RUNNING = "running"


class ContextAgentReads:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        messages: ContextExecutionMessages,
        coordinator: ContextAdmissionCoordinator,
        directory: Callable[[], ContextDirectory],
    ) -> None:
        self._access = access
        self._messages = messages
        self._coordinator = coordinator
        self._directory = directory

    async def list_targets(
        self, caller: ContextCaller, *, include_archived: bool
    ) -> tuple[ContextId, ...]:
        async with self._coordinator.hold():
            # Target selection is preparation: it runs before the effect
            # barrier, while the operation is only request-committed.
            await self._access.validate_preparation(
                caller,
                ContextHostOperation.LIST,
                {"include_archived": include_archived},
            )
            selected: list[ContextId] = []
            for entry in self._directory().entries:
                if (
                    entry.phase is not ContextProvisioningPhase.READY
                    or entry.intent.parent_context_id != caller.context_id
                ):
                    continue
                try:
                    state = await self._access.preparation_target(
                        caller, entry.intent.context_id, FileAccess.READ_ONLY
                    )
                except ContextAccessDenied:
                    continue
                except ContextRuntimeUnavailableError:
                    # The directory names it as this caller's child; its owner
                    # cannot say more, so it is listed as unknown.
                    selected.append(entry.intent.context_id)
                    continue
                if state.record.parent_context_id != caller.context_id:
                    continue
                if (
                    not include_archived
                    and state.record.lifecycle is not ContextLifecycle.OPEN
                ):
                    continue
                selected.append(entry.intent.context_id)
            return tuple(selected)

    async def list(
        self,
        caller: ContextCaller,
        *,
        include_archived: bool,
        context_ids: tuple[ContextId, ...],
    ) -> JsonObject:
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller,
                ContextHostOperation.LIST,
                {"include_archived": include_archived},
            )
            children: list[JsonObject] = []
            for context_id in context_ids:
                try:
                    state = await self._access.target(
                        caller, context_id, FileAccess.READ_ONLY
                    )
                except ContextAccessDenied:
                    continue
                except ContextRuntimeUnavailableError as unavailable:
                    # A Handle the Agent can still address: it states which
                    # Context is down and why, as a call through it would.
                    children.append(
                        {
                            **unavailable.agent_handle_fields(context_id),
                            "parent_context_id": caller.context_id,
                        }
                    )
                    continue
                if state.record.parent_context_id != caller.context_id:
                    continue
                if (
                    not include_archived
                    and state.record.lifecycle is not ContextLifecycle.OPEN
                ):
                    continue
                observation = await with_recorded_result(
                    await self._access.read(context_id, context_read_observation),
                    self._messages,
                )
                children.append(observation.model_dump(mode="json"))
            return _JSON.validate_python({"items": children})

    async def search(
        self,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        query: str,
        plane: SearchPlane,
        limit: int | None,
        arguments: JsonObject,
    ) -> JsonObject:
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.SEARCH, arguments
            )
            await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            return await ContextHistorySearch(self._access).search(
                context_id=context_id, query=query, plane=plane, limit=limit
            )


def _numbered_history_item(rows: RowReader, step_seq: int) -> JsonObject:
    """The CodeRun a released build ran as its Step of this number."""

    for figures in rows.figures(CODE_RUN_RECORD, CodeRunFigures):
        if figures.seq == step_seq:
            ended = ended_code_run(rows, figures.code_run_id)
            if ended is not None and ended.archived is not None:
                return _archived_history_item(ended)
    raise LookupError("Run has no Step at the selected index")


def _archived_history_item(ended: EndedCodeRun) -> JsonObject:
    record, outcome, archived = ended
    if archived is None:
        raise ValueError("Only a CodeRun of a released build has an archive")
    return {
        "code_run_id": str(record.code_run_id),
        "step": record.seq,
        "code": archived.code,
        "output": archived.stdout,
        "result": archived.value,
        "error": outcome.detail or None,
        "status": outcome.outcome.value,
    }


@dataclass(frozen=True)
class ContextHistoryPage:
    items: list[JsonObject]
    next_before: MessageId | None = None

    def response(self, context_id: ContextId) -> JsonObject:
        rows: list[JsonValue] = [*self.items]
        response: JsonObject = {"context_id": context_id, "n": len(rows), "items": rows}
        if self.next_before is not None:
            response["next_before"] = self.next_before
        return response


def _firing_item(
    rows: RowReader, fired: EventOccurrence | StoredRowInvalid
) -> JsonObject | None:
    """What one firing ran and how it ended, None when it ran nothing."""

    if isinstance(fired, StoredRowInvalid):
        return {"fired_message_id": fired.key, "unreadable": str(fired)}
    ran: JsonObject
    if (command := released_command(rows, fired)) is not None:
        outcome, error = command_end(command)
        ran = {
            "result": None if command.result is None else command.result.value,
            "error": error,
            "status": _RUNNING if outcome is None else outcome.value,
        }
    elif (ended := ended_or_unreadable(rows, fired.code_run_id)) is not None:
        ran = _history_item(rows, ended)
    elif rows.get(CODE_RUN_RECORD, str(fired.code_run_id)) is not None:
        ran = {
            "code_run_id": fired.code_run_id,
            "code": code_of(rows, fired.code_run_id),
            "status": _RUNNING,
        }
    else:
        return None
    return {
        "fired_message_id": fired.message_id,
        "fired_at": float(fired.occurred_at),
        **ran,
    }


def _firings_page(
    rows: RowReader,
    subscription_id: SubscriptionId,
    *,
    limit: int,
    before: MessageId | None,
) -> ContextHistoryPage:
    """The last firings of a subscription before one of them, that ran something."""

    found: list[JsonObject] = []
    while len(found) <= limit:
        page = occurrences(
            rows, subscription_id=subscription_id, before=before, limit=limit
        )
        if not page:
            break
        for fired in page:
            before = MessageId(
                fired.key if isinstance(fired, StoredRowInvalid) else fired.message_id
            )
            if (item := _firing_item(rows, fired)) is not None:
                found.append(item)
    shown = found[:limit]
    return ContextHistoryPage(
        items=list(reversed(shown)),
        next_before=MessageId(str(shown[-1]["fired_message_id"]))
        if len(found) > limit
        else None,
    )


def _ref_record(rows: RowReader, ref: str, reader: InputReader) -> JsonObject:
    """The exact record one context-entry source names, or that it is damaged."""

    try:
        return _named_record(rows, ref, reader)
    except StoredRowInvalid as damage:
        return {"ref": ref, "unreadable": str(damage)}


def _named_record(rows: RowReader, ref: str, reader: InputReader) -> JsonObject:
    posted = rows.get(MESSAGE, ref)
    if posted is not None:
        return {"ref": ref, "message": posted.model_dump(mode="json")}
    ended = ended_code_run(rows, CodeRunId(ref))
    if ended is not None:
        return {
            "ref": ref,
            "code": code_of(rows, ended.record.code_run_id)
            if ended.archived is None
            else ended.archived.code,
            **({} if ended.archived is None else {"output": ended.archived.stdout}),
            "settlement": ended.outcome.model_dump(mode="json"),
        }
    if rows.get(CODE_RUN_RECORD, ref) is not None:
        return {"ref": ref, "code": code_of(rows, CodeRunId(ref))}
    note = rows.get(NOTE, ref)
    if note is not None:
        return {"ref": ref, "inference_note": note.text}
    item = rows.get(WORK_ITEM, ref)
    if item is not None:
        ended = last_end(rows, item.work_item_id)
        return {
            "ref": ref,
            "work_item": item.model_dump(mode="json"),
            **({} if ended is None else {"last_end": ended.model_dump(mode="json")}),
        }
    entry = find_input(rows, MessageId(ref))
    if entry is not None:
        said = what_input_says(rows, entry, reader)
        return {"ref": ref, "input": {"kind": str(said.name), "body": said.body}}
    return {"ref": ref, "missing": "No record with this id is kept in this Context."}


def _ended_code_runs(
    rows: ContextRows,
    *,
    limit: int,
    before: MessageId | None,
    work_item_id: WorkItemId | None,
) -> tuple[EndedCodeRun | UnreadableCodeRun, ...]:
    """The CodeRuns that ended last before a Message, newest first."""

    number = None
    if before is not None:
        # A CodeRun whose record is damaged continues a page by its own id.
        ((_number, key),) = rows.keys(CODE_RUN_RECORD, "settled", str(before)) or (
            (0, (str(before),)),
        )
        number = rows.number(CODE_RUN_SETTLEMENT, *key)
        if number is None:
            raise LookupError("History cursor was not found in this Context")
    found: list[EndedCodeRun | UnreadableCodeRun] = []
    while len(found) < limit:
        page = rows.readable(
            CODE_RUN_SETTLEMENT, RowPage(before=number, limit=limit, newest_first=True)
        )
        if not page:
            break
        number = page[-1][0]
        for _number, outcome in page:
            if isinstance(outcome, StoredRowInvalid):
                # Nobody can tell whether it belongs to the asked WorkItem.
                if len(found) < limit:
                    found.append(UnreadableCodeRun(CodeRunId(outcome.key), outcome))
                continue
            if work_item_id is not None and not _changed_work(
                rows, outcome.claim, work_item_id
            ):
                continue
            ended = ended_or_unreadable(rows, outcome.claim.code_run_id)
            if ended is not None and len(found) < limit:
                found.append(ended)
    return tuple(found)


def _changed_work(
    rows: ContextRows, claim: CodeRunClaim, work_item_id: WorkItemId
) -> bool:
    """Whether a call of this code created, started or completed the WorkItem."""

    return any(
        operation.request.name in {CREATE_WORK, START_WORK, COMPLETE_WORK}
        and operation.result is not None
        and isinstance(value := operation.result.value, dict)
        and value.get("work_item_id") == work_item_id
        and value.get("context_id") == rows.context.context_id
        for operation in rows.where(OPERATION, "claim", str(claim.claim_id))
    )


async def context_execution_history(
    reads: ContextReads,
    context_id: ContextId,
    *,
    limit: int,
    step_seq: int | None = None,
    before: MessageId | None = None,
    work_item_id: WorkItemId | None = None,
    subscription_id: SubscriptionId | None = None,
    refs: tuple[str, ...] = (),
    timezone_name: str | None,
) -> ContextHistoryPage:
    """Project exact execution facts after the caller has been authorized."""
    if refs:
        if step_seq is not None or before is not None or work_item_id is not None:
            raise ValueError("History refs are read alone, without a cursor or filter")
        reader = InputReader(timezone_name)
        records = await reads.read(
            context_id, lambda rows: [_ref_record(rows, ref, reader) for ref in refs]
        )
        return ContextHistoryPage(items=records)
    if step_seq is not None:
        if before is not None or work_item_id is not None:
            raise ValueError(
                "History cursor or WorkItem cannot be combined with Step index"
            )
        return ContextHistoryPage(
            items=[
                await reads.read(
                    context_id, lambda rows: _numbered_history_item(rows, step_seq)
                )
            ]
        )

    if subscription_id is not None:
        return await reads.read(
            context_id,
            lambda rows: _firings_page(
                rows, subscription_id, limit=limit, before=before
            ),
        )
    return await reads.read(
        context_id,
        partial(_history_page, limit=limit, before=before, work_item_id=work_item_id),
    )


def _history_item(
    rows: RowReader, ended: EndedCodeRun | UnreadableCodeRun
) -> JsonObject:
    if isinstance(ended, UnreadableCodeRun):
        return ended.item()
    if ended.archived is not None:
        return _archived_history_item(ended)
    return code_run_history_item(rows, ended)


def _continues_at(ended: EndedCodeRun | UnreadableCodeRun) -> MessageId:
    """What the next page is asked with."""

    if isinstance(ended, UnreadableCodeRun):
        return MessageId(ended.code_run_id)
    return ended.terminal_id


def _history_page(
    rows: ContextRows,
    *,
    limit: int,
    before: MessageId | None,
    work_item_id: WorkItemId | None,
) -> ContextHistoryPage:
    newest = _ended_code_runs(
        rows, limit=limit + 1, before=before, work_item_id=work_item_id
    )
    shown = newest[:limit]
    return ContextHistoryPage(
        items=[_history_item(rows, ended) for ended in reversed(shown)],
        next_before=_continues_at(shown[-1]) if len(newest) > limit else None,
    )
