"""Agent observations over explicitly authorized canonical Context snapshots."""

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller, ContextHostOperation
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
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
from perdura.kernel.context.observation import context_read_observation
from perdura.kernel.context.state import ContextState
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
from perdura.primitive.identities import ContextId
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
    ) -> JsonObject:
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
                selected = tuple(step for step in steps if int(step.seq) == step_seq)
                if not selected:
                    raise LookupError("Run has no Step at the selected index")
                chosen = selected[0]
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
            return {
                "context_id": context_id,
                "n": len(selected),
                "items": [
                    {
                        "step_id": step.step_id,
                        "step": int(step.seq),
                        "code": None
                        if step.execution is None
                        else step.execution.canonical_code,
                        "output": None
                        if step.execution is None
                        else step.execution.text_output.display,
                        "result": None
                        if step.terminal is None or step.terminal.output is None
                        else step.terminal.output.value_excerpt,
                        "error": None
                        if step.terminal is None or step.terminal.error is None
                        else step.terminal.error.agent_sentence,
                        "status": None
                        if step.terminal is None
                        else step.terminal.kind.value,
                    }
                    for step in selected
                ],
            }


class _SearchReads:
    def __init__(self, access: ContextExecutionAccess) -> None:
        self._access = access

    async def search_snapshot(
        self, caller: ContextCaller, context_id: ContextId
    ) -> ContextState:
        return await self._access.target(caller, context_id, FileAccess.READ_ONLY)
