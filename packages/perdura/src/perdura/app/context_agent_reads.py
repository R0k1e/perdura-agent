"""Agent observations over explicitly authorized canonical Context snapshots."""

from collections.abc import Callable
from dataclasses import dataclass

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.tool.handle_status import ReferenceState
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
from perdura.app.context_search import ContextHistorySearch
from perdura.kernel.context.code_run_definitions import (
    CodeRunSubmitted,
    code_run_settlement_command_id,
)
from perdura.kernel.context.observation import context_read_observation
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.execution.admitted_history import (
    HistoryOutsideWindow,
    admitted_step_floor,
    history_reading_step,
    step_is_inside,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.projections import StepProjection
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
        past_is_retrievable: bool = True,
    ) -> None:
        self._access = access
        self._messages = messages
        self._coordinator = coordinator
        self._directory = directory
        self._past_is_retrievable = past_is_retrievable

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
                except ContextRuntimeUnavailableError:
                    # A Handle the Agent can still address: each call through
                    # it states which Context is down and why.
                    children.append(
                        {
                            "context_id": context_id,
                            "parent_context_id": caller.context_id,
                            "reference": ReferenceState.UNKNOWN.value,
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
                children.append(
                    {
                        **observation.model_dump(mode="json"),
                        "operation_id": None
                        if state.record.goal_signature.creator is None
                        else state.record.goal_signature.creator.operation_id,
                    }
                )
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
            caller_state = await self._access.validate_call(
                caller, ContextHostOperation.SEARCH, arguments
            )
            return await ContextHistorySearch(
                _SearchReads(self._access),
                past_is_retrievable=self._past_is_retrievable,
            ).search(
                caller=caller,
                context_id=context_id,
                query=query,
                plane=plane,
                limit=limit,
                caller_state=caller_state,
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
    ) -> JsonObject:
        if before is not None and step_seq is not None:
            raise ValueError("History cursor and Step index cannot be combined")
        if work_item_id is not None and step_seq is not None:
            raise ValueError("WorkItem history and Step index cannot be combined")
        if limit < 1 or (step_seq is not None and step_seq < 0):
            raise ValueError(
                "Run history requires a positive limit and nonnegative Step index"
            )
        async with self._coordinator.hold():
            caller_state = await self._access.validate_call(
                caller, ContextHostOperation.HISTORY, arguments
            )
            state = await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            steps = state.steps
            if work_item_id is not None:
                steps = tuple(
                    step
                    for step in steps
                    if _step_matches_work_item(state, step, work_item_id)
                )
            reading = history_reading_step(
                caller_state,
                caller,
                target_context_id=context_id,
                past_is_retrievable=self._past_is_retrievable,
            )
            floor = (
                None
                if reading is None
                else admitted_step_floor(
                    reading, past_is_retrievable=self._past_is_retrievable
                )
            )
            if step_seq is not None:
                chosen = _history_step(steps, step_seq)
                selected = (chosen,)
                if reading is not None and not step_is_inside(
                    chosen, reading=reading, floor=floor
                ):
                    raise HistoryOutsideWindow(
                        reading,
                        target_context_id=context_id,
                        requested_step=step_seq,
                    )
            else:
                visible = (
                    steps
                    if reading is None
                    else tuple(
                        step
                        for step in steps
                        if step_is_inside(step, reading=reading, floor=floor)
                    )
                )
                selected = visible[-limit:]
            if (
                step_seq is None
                and reading is None
                and (
                    state.code_runs.settled
                    or before is not None
                    or work_item_id is not None
                )
            ):
                page = await context_execution_history(
                    self._messages,
                    state,
                    limit=limit,
                    before=before,
                    work_item_id=work_item_id,
                )
                return page.response(context_id)
            if before is not None:
                raise ValueError("Cursor history requires a retrievable past")
            first = (
                selected[0]
                if step_seq is None and reading is None and len(steps) > limit
                else None
            )
            return ContextHistoryPage(
                items=[_step_history_item(step) for step in selected],
                next_before=None
                if first is None
                else first.terminal_message_id or first.started_message_id,
            ).response(context_id)


def _history_step(steps: tuple[StepProjection, ...], step_seq: int) -> StepProjection:
    for step in steps:
        if int(step.seq) == step_seq:
            return step
    raise LookupError("Run has no Step at the selected index")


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


async def context_execution_history(
    messages: ContextExecutionMessages,
    state: ContextState,
    *,
    limit: int,
    step_seq: int | None = None,
    before: MessageId | None = None,
    work_item_id: WorkItemId | None = None,
) -> ContextHistoryPage:
    """Project exact execution facts after the caller has been authorized."""
    if step_seq is not None:
        if before is not None or work_item_id is not None:
            raise ValueError(
                "History cursor or WorkItem cannot be combined with Step index"
            )
        return ContextHistoryPage(
            items=[_step_history_item(_history_step(state.steps, step_seq))]
        )

    context_id = state.record.context_id
    cutoff = None
    if before is not None:
        found = await messages.get_message(context_id, before)
        if found is None:
            raise LookupError("History cursor was not found in this Context")
        cutoff = found[0]

    rows: list[tuple[LogPosition, MessageId, JsonObject]] = []
    for step in reversed(state.steps):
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
        terminal_id = derive_message_id(
            code_run_settlement_command_id(claim.claim_id), 0
        )
        settled = await messages.get_message(context_id, terminal_id)
        if settled is None or settled[2].data != outcome:
            raise LookupError("Execution history is missing its exact CodeRun terminal")
        if cutoff is not None and settled[0] >= cutoff:
            continue
        submission_id = derive_message_id(CommandId(str(claim.code_run_id)), 0)
        submitted = await messages.get_message(context_id, submission_id)
        source = None if submitted is None else submitted[2].data
        if (
            not isinstance(source, CodeRunSubmitted)
            or source.context_id != context_id
            or source.code_run_id != claim.code_run_id
        ):
            raise LookupError("Execution history is missing its exact CodeRun source")
        rows.append(
            (
                settled[0],
                terminal_id,
                {
                    "code_run_id": claim.code_run_id,
                    "source_message_id": submission_id,
                    "terminal_message_id": terminal_id,
                    "code": source.canonical_code,
                    "result": outcome.value_excerpt,
                    "error": outcome.detail or None,
                    "status": outcome.outcome.value,
                },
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
    def __init__(self, access: ContextExecutionAccess) -> None:
        self._access = access

    async def search_snapshot(
        self, caller: ContextCaller, context_id: ContextId
    ) -> ContextState:
        return await self._access.target(caller, context_id, FileAccess.READ_ONLY)
