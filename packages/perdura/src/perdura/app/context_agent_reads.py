"""What an Agent reads of the Contexts it may see: their list, history and search."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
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
    code_run_history_item,
    ended_code_run,
    read_code_run_submission,
)
from perdura.app.context_search import ContextHistorySearch
from perdura.kernel.context.code_run_definitions import CodeRunSubmitted
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunFigures,
    CodeRunId,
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
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.context.work.end_rows import last_end
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    WorkItemId,
)
from pydantic import TypeAdapter

_JSON = TypeAdapter(JsonObject)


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
            return await ContextHistorySearch(self._access, self._messages).search(
                context_id=context_id, query=query, plane=plane, limit=limit
            )

    async def history(
        self,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        limit: int,
        step_seq: int | None,
        arguments: JsonObject,
        before: MessageId | None = None,
        work_item_id: WorkItemId | None = None,
        refs: tuple[str, ...] = (),
    ) -> JsonObject:
        if refs:
            async with self._coordinator.hold():
                await self._access.validate_call(
                    caller, ContextHostOperation.HISTORY, arguments
                )
                await self._access.target(caller, context_id, FileAccess.READ_ONLY)
                page = await context_execution_history(
                    self._access, self._messages, context_id, limit=limit, refs=refs
                )
                return page.response(context_id)
        if before is not None and step_seq is not None:
            raise ValueError("History cursor and Step index cannot be combined")
        if work_item_id is not None and step_seq is not None:
            raise ValueError("WorkItem history and Step index cannot be combined")
        if limit < 1 or (step_seq is not None and step_seq < 0):
            raise ValueError(
                "Run history requires a positive limit and nonnegative Step index"
            )
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.HISTORY, arguments
            )
            await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            page = await context_execution_history(
                self._access,
                self._messages,
                context_id,
                limit=limit,
                step_seq=step_seq,
                before=before,
                work_item_id=work_item_id,
            )
            return page.response(context_id)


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


def _ref_record(rows: RowReader, ref: str) -> JsonObject | EndedCodeRun:
    """The exact record one context-entry source names.

    A CodeRun comes as it is, because its code may lie in a Message.
    """

    posted = rows.get(MESSAGE, ref)
    if posted is not None:
        return {"ref": ref, "message": posted.model_dump(mode="json")}
    ended = ended_code_run(rows, CodeRunId(ref))
    if ended is not None:
        return ended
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
    return {"ref": ref, "missing": "No record with this id is kept in this Context."}


async def _code_run_record(
    messages: ContextExecutionMessages, context_id: ContextId, ended: EndedCodeRun
) -> JsonObject:
    if ended.archived is not None:
        code = ended.archived.code
    else:
        submitted = await messages.get_message(
            context_id, ended.record.submitted_message_id
        )
        source = None if submitted is None else submitted[2].data
        code = source.canonical_code if isinstance(source, CodeRunSubmitted) else None
    return {
        "ref": str(ended.record.code_run_id),
        "code": code,
        "settlement": ended.outcome.model_dump(mode="json"),
    }


def _ended_code_runs(
    rows: ContextRows,
    *,
    limit: int,
    before: MessageId | None,
    work_item_id: WorkItemId | None,
) -> tuple[EndedCodeRun, ...]:
    """The CodeRuns that ended last before a Message, newest first."""

    number = None
    if before is not None:
        cursor = next(iter(rows.where(CODE_RUN_RECORD, "settled", str(before))), None)
        if cursor is None:
            raise LookupError("History cursor was not found in this Context")
        number = rows.number(CODE_RUN_SETTLEMENT, str(cursor.code_run_id))
    found: list[EndedCodeRun] = []
    while len(found) < limit:
        page = rows.page(
            CODE_RUN_SETTLEMENT, RowPage(before=number, limit=limit, newest_first=True)
        )
        if not page:
            break
        number = page[-1][0]
        for _number, outcome in page:
            if work_item_id is not None and not _changed_work(
                rows, outcome.claim, work_item_id
            ):
                continue
            ended = ended_code_run(rows, outcome.claim.code_run_id)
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
    messages: ContextExecutionMessages,
    context_id: ContextId,
    *,
    limit: int,
    step_seq: int | None = None,
    before: MessageId | None = None,
    work_item_id: WorkItemId | None = None,
    refs: tuple[str, ...] = (),
) -> ContextHistoryPage:
    """Project exact execution facts after the caller has been authorized."""
    if refs:
        if step_seq is not None or before is not None or work_item_id is not None:
            raise ValueError("History refs are read alone, without a cursor or filter")
        records = await reads.read(
            context_id, lambda rows: tuple(_ref_record(rows, ref) for ref in refs)
        )
        return ContextHistoryPage(
            items=[
                await _code_run_record(messages, context_id, record)
                if isinstance(record, EndedCodeRun)
                else record
                for record in records
            ]
        )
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

    newest = await reads.read(
        context_id,
        partial(
            _ended_code_runs, limit=limit + 1, before=before, work_item_id=work_item_id
        ),
    )
    shown = newest[:limit]
    return ContextHistoryPage(
        items=[
            _archived_history_item(ended)
            if ended.archived is not None
            else code_run_history_item(
                await read_code_run_submission(messages, context_id, ended.record),
                ended,
            )
            for ended in reversed(shown)
        ],
        next_before=shown[-1].terminal_id if len(newest) > limit else None,
    )
