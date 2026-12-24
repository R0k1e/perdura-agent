"""Agent observations over explicitly authorized canonical Context snapshots."""

from collections.abc import Callable
from dataclasses import dataclass

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.search_plane import SearchPlane
from perdura.app.archived_code_runs import archived_code_run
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
    code_run_history_item,
    read_code_run_submission,
)
from perdura.app.context_search import ContextHistorySearch
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_definitions import (
    CodeRunSubmitted,
    code_run_settlement_command_id,
)
from perdura.kernel.context.code_run_state import CodeRunRecord, CodeRunSettlement
from perdura.kernel.context.observation import context_read_observation
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.steps import StepProjection
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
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
                observation = await context_read_observation(state, self._messages)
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
            return await ContextHistorySearch(
                _SearchReads(self._access, self._messages)
            ).search(
                caller=caller,
                context_id=context_id,
                query=query,
                plane=plane,
                limit=limit,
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
                state = await self._access.target(
                    caller, context_id, FileAccess.READ_ONLY
                )
                page = await context_execution_history(
                    self._messages, state, limit=limit, refs=refs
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
            state = await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            steps = legacy_steps.retained_steps(state)
            if work_item_id is not None:
                steps = tuple(
                    step
                    for step in steps
                    if _step_matches_work_item(state, step, work_item_id)
                )
            if step_seq is not None:
                return ContextHistoryPage(
                    items=[_numbered_history_item(state, steps, step_seq)]
                ).response(context_id)
            selected = steps[-limit:]
            if step_seq is None and (
                state.code_runs.settled
                or before is not None
                or work_item_id is not None
            ):
                page = await context_execution_history(
                    self._messages,
                    state,
                    limit=limit,
                    before=before,
                    work_item_id=work_item_id,
                )
                return page.response(context_id)
            first = selected[0] if step_seq is None and len(steps) > limit else None
            return ContextHistoryPage(
                items=[_step_history_item(step) for step in selected],
                next_before=None
                if first is None
                else first.terminal_message_id or first.started_message_id,
            ).response(context_id)


def _numbered_history_item(
    state: ContextState, steps: tuple[StepProjection, ...], step_seq: int
) -> JsonObject:
    """The execution at one number: a Step, or a CodeRun a released build ran."""

    for step in steps:
        if int(step.seq) == step_seq:
            return _step_history_item(step)
    for record in state.code_runs.records:
        if record.seq != step_seq:
            continue
        archived = archived_code_run(state, str(record.code_run_id))
        outcome = state.code_runs.settlement(record.code_run_id)
        if archived is not None and outcome is not None:
            return _archived_history_item(record, archived, outcome)
    raise LookupError("Run has no Step at the selected index")


def _archived_history_item(
    record: CodeRunRecord, archived: ArchivedCodeRun, outcome: CodeRunSettlement
) -> JsonObject:
    return {
        "code_run_id": str(record.code_run_id),
        "step": record.seq,
        "code": archived.code,
        "output": archived.stdout,
        "result": None,
        "error": outcome.detail or None,
        "status": outcome.outcome.value,
    }


def _step_matches_work_item(
    state: ContextState, step: StepProjection, work_item_id: WorkItemId
) -> bool:
    item = state.work.get(work_item_id)
    return item is not None and (
        work_item_id in step.work_item_ids or step.step_id in item.activity_step_ids
    )


def _step_history_item(step: StepProjection) -> JsonObject:
    execution = step.execution
    terminal = step.terminal
    return {
        "code_run_id": step.step_id,
        "step_id": step.step_id,
        "step": int(step.seq),
        "code": None if execution is None else execution.canonical_code,
        "output": None if execution is None else execution.text_output.display,
        "result": None
        if terminal is None or terminal.output is None
        else terminal.output.value_excerpt,
        "error": None
        if terminal is None or terminal.error is None
        else terminal.error.agent_sentence,
        "status": None if terminal is None else terminal.kind.value,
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


async def _ref_record(
    messages: ContextExecutionMessages, state: ContextState, ref: str
) -> JsonObject:
    """The exact record one context-entry source names."""

    context_id = state.record.context_id
    posted = message_by_id(state.communication, MessageId(ref))
    if posted is not None:
        return {"ref": ref, "message": posted.model_dump(mode="json")}
    for outcome in state.code_runs.settled:
        if str(outcome.claim.code_run_id) != ref:
            continue
        archived = archived_code_run(state, ref)
        if archived is not None:
            return {
                "ref": ref,
                "code": archived.code,
                "settlement": outcome.model_dump(mode="json"),
            }
        submitted = await messages.get_message(
            context_id, derive_message_id(CommandId(ref), 0)
        )
        source = None if submitted is None else submitted[2].data
        return {
            "ref": ref,
            "code": source.canonical_code
            if isinstance(source, CodeRunSubmitted)
            else None,
            "settlement": outcome.model_dump(mode="json"),
        }
    for note in state.code_runs.notes:
        if str(note.inference_id) == ref:
            return {"ref": ref, "inference_note": note.text}
    for step in legacy_steps.retained_steps(state):
        if str(step.step_id) == ref:
            return {"ref": ref, **_step_history_item(step)}
    item = state.work.get(WorkItemId(ref))
    if item is not None:
        return {"ref": ref, "work_item": item.model_dump(mode="json")}
    return {"ref": ref, "missing": "No record with this id is kept in this Context."}


async def context_execution_history(
    messages: ContextExecutionMessages,
    state: ContextState,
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
        return ContextHistoryPage(
            items=[await _ref_record(messages, state, ref) for ref in refs]
        )
    if step_seq is not None:
        if before is not None or work_item_id is not None:
            raise ValueError(
                "History cursor or WorkItem cannot be combined with Step index"
            )
        return ContextHistoryPage(
            items=[
                _numbered_history_item(
                    state, legacy_steps.retained_steps(state), step_seq
                )
            ]
        )

    context_id = state.record.context_id
    cutoff = None
    if before is not None:
        found = await messages.get_message(context_id, before)
        if found is None:
            raise LookupError("History cursor was not found in this Context")
        cutoff = found[0]

    rows: list[tuple[LogPosition, MessageId, JsonObject]] = []
    for step in reversed(legacy_steps.retained_steps(state)):
        if work_item_id is not None and not _step_matches_work_item(
            state, step, work_item_id
        ):
            continue
        terminal_id = step.terminal_message_id or step.started_message_id
        located = await messages.get_message(context_id, terminal_id)
        if located is None:
            raise LookupError("Execution history is missing a recorded Step")
        if cutoff is not None and located[0] >= cutoff:
            continue
        rows.append((located[0], terminal_id, _step_history_item(step)))
        if len(rows) > limit:
            break

    code_count = 0
    for outcome in reversed(state.code_runs.settled):
        claim = outcome.claim
        if work_item_id is not None and not any(
            operation.request.name in {CREATE_WORK, START_WORK, COMPLETE_WORK}
            and operation.result is not None
            and isinstance(operation.result.value, dict)
            and operation.result.value.get("work_item_id") == work_item_id
            and operation.result.value.get("context_id") == context_id
            for operation in state.operations.of_code_run(claim.claim_id)
        ):
            continue
        archived = archived_code_run(state, str(claim.code_run_id))
        record = state.code_runs.record(claim.code_run_id)
        if archived is not None and record is not None:
            # A CodeRun a released build ran ends with its Step's end.
            if record.settled_message_id is None:
                raise LookupError("Execution history is missing a recorded Step end")
            located = await messages.get_message(context_id, record.settled_message_id)
            if located is None:
                raise LookupError("Execution history is missing a recorded Step end")
            if cutoff is not None and located[0] >= cutoff:
                continue
            rows.append(
                (
                    located[0],
                    record.settled_message_id,
                    _archived_history_item(record, archived, outcome),
                )
            )
            code_count += 1
            if code_count > limit:
                break
            continue
        terminal_id = derive_message_id(
            code_run_settlement_command_id(claim.claim_id), 0
        )
        settled = await messages.get_message(context_id, terminal_id)
        if (
            settled is None
            or not isinstance(terminal := settled[2].data, CodeRunSettlement)
            or terminal.current_projection() != outcome
        ):
            raise LookupError("Execution history is missing its exact CodeRun terminal")
        if cutoff is not None and settled[0] >= cutoff:
            continue
        submission_id = derive_message_id(CommandId(str(claim.code_run_id)), 0)
        source = await read_code_run_submission(
            messages, context_id, claim.code_run_id, submission_id
        )
        rows.append(
            (
                settled[0],
                terminal_id,
                code_run_history_item(source, outcome, submission_id, terminal_id),
            )
        )
        code_count += 1
        if code_count > limit:
            break
    rows.sort(key=lambda row: row[0])
    return ContextHistoryPage(
        items=[item for _, _, item in rows[-limit:]],
        next_before=rows[-limit][1] if len(rows) > limit else None,
    )


class _SearchReads:
    def __init__(
        self, access: ContextExecutionAccess, messages: ContextExecutionMessages
    ) -> None:
        self._access = access
        self._messages = messages

    async def search_snapshot(
        self, caller: ContextCaller, context_id: ContextId
    ) -> ContextState:
        return await self._access.target(caller, context_id, FileAccess.READ_ONLY)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self._messages.get_message(context_id, message_id)
