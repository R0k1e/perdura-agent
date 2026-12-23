"""Native Context Work operations executed inside the admitted source guard."""

from typing import Protocol

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
    WorkOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.execution.work_operations import WorkRequest, require_work_request
from perdura.abi.json import JsonObject, JsonValue, validate_json_object_projection
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.kernel.context.observation import active_agent_subscriptions
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.claim_revision import dropped_required_goal_tokens
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.decisions import decide_complete_work_item
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCancellationReason,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.projection import project_work_item_handle_data
from perdura.kernel.context.work.publications import PublicationFile
from perdura.kernel.context.work.records import WorkPhase, WorkReturn, WorkWait
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.context.work.waits import work_wait_ended, work_wait_for
from perdura.kernel.context.work_ref_locations import work_ref_locations
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id, work_item_id_forms
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_VALUE = TypeAdapter(JsonValue)


class PreparedWorkOperation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation: WorkOperation
    work_item_id: WorkItemId | None = None
    command: Command | None = None
    phase: str = ""
    include_terminal: bool = False
    files: tuple[str, ...] = ()
    title: str | None = None


class RunMessageContext(Protocol):
    @property
    def context_id(self) -> ContextId: ...
    @property
    def run_id(self) -> RunId: ...
    @property
    def step_id(self) -> StepId: ...
    @property
    def user_timezone(self) -> str | None: ...

    def snapshot(self) -> ContextState: ...
    def clock(self) -> OccurredAt: ...
    def command_id(self, operation: str) -> CommandId: ...
    async def submit(self, command: Command) -> AppendReceipt: ...


class RunWorkOperationContext(RunMessageContext, Protocol):
    @property
    def operation_id(self) -> OperationId: ...

    @property
    def origin_run_id(self) -> RunId | None:
        """The Run of a Step's call; None for a call of code."""
        ...

    @property
    def origin_step_id(self) -> StepId | None: ...

    @property
    def code_claim_id(self) -> MessageId | None:
        """The claim of the code that calls; None for a Step's call."""
        ...

    @property
    def source_versions(self) -> tuple[SourceRead, ...]:
        """The source versions this call rests on."""
        ...

    async def work_result_files(
        self, files: tuple[str, ...], command_id: CommandId
    ) -> tuple[PublicationFile, ...]: ...


class DoneWhenDropsGoalTokens(ValueError):
    """An updated done_when dropped a path or token the goal still requires.

    Expected: the Agent is told which tokens to keep and that the WorkItem is
    unchanged.
    """

    def __init__(self, *, work_item_id: WorkItemId, dropped: tuple[str, ...]) -> None:
        self.dropped = dropped
        super().__init__(
            "RunWorkOperations.work: update(done_when) dropped a path or required "
            "token that remains in the Run goal; "
            f"work_item_id={work_item_id!r} dropped={list(dropped)!r}"
        )

    @property
    def agent_sentence(self) -> str:
        kept = ", ".join(repr(token) for token in self.dropped)
        return (
            f"update(done_when=...) left out {kept}, which the goal still "
            "requires, so the WorkItem is unchanged. State done_when again with "
            "them kept. See man('work')."
        )


class RunWorkOperations:
    def __init__(self, context: RunWorkOperationContext) -> None:
        self.context = context

    async def prepare(
        self, operation: WorkOperation, request: WorkRequest, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        require_work_request(operation, request)
        if request.context_id not in {None, self.context.context_id}:
            raise PermissionError("Work Handle receiver belongs to another Context")
        target = ContextPermissionObject(
            instance_id=ctx.instance_id, context_id=self.context.context_id
        )
        read = PermissionRequirement(object=target, level=PermissionLevel.READ)
        await require_run_owned_operations(ctx).require_permissions(
            (read,), reason="Read the actual Context Work targets", ownership=(read,)
        )
        arguments = validate_json_object_projection(
            request.model_dump(mode="json", exclude_unset=True),
            location="Work operation request",
        )
        # Optional receiver absence is distinct from a foreign explicit receiver.
        if arguments.get("context_id") is None:
            arguments.pop("context_id", None)
        item_id = (
            self._created_work_item_id()
            if operation is WorkOperation.CREATE
            else WorkItemId(_required_text(arguments, "work_item_id"))
            if operation is not WorkOperation.LIST
            else None
        )
        if operation not in {WorkOperation.CREATE, WorkOperation.LIST}:
            self.authorize_owned_effect(operation, arguments)
        command = None
        if operation not in {WorkOperation.LIST, WorkOperation.VIEW}:
            if operation is WorkOperation.UPDATE:
                self._reject_claim_that_drops_required_tokens(arguments)
            if not (
                operation is WorkOperation.CANCEL
                and self._work_item_has_ended(arguments)
            ) and not self._only_declares_an_ended_wait(operation, arguments):
                command = self._work_command(operation, arguments)
        requirement = PermissionRequirement(
            object=target,
            level=PermissionLevel.READ
            if operation in {WorkOperation.LIST, WorkOperation.VIEW}
            else PermissionLevel.READ_WRITE,
        )
        file_values = arguments.get("files", [])
        if not isinstance(file_values, list) or not all(
            isinstance(path, str) for path in file_values
        ):
            raise ValueError("Work result files must be a list of paths")
        return PreparedEffect(
            provider_input=PreparedWorkOperation(
                operation=operation,
                work_item_id=item_id,
                command=command,
                phase=str(arguments.get("phase") or ""),
                include_terminal=bool(arguments.get("include_terminal", False)),
                files=tuple(str(path) for path in file_values),
                title=_optional_text(arguments, "title"),
            ),
            _execute=self.execute_prepared,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def execute_prepared(
        self, prepared: PreparedWorkOperation, ctx: StepKernelCtx
    ) -> JsonValue:
        if prepared.operation is WorkOperation.LIST:
            return self._list_work_filtered(
                prepared.phase, include_terminal=prepared.include_terminal
            )
        if prepared.work_item_id is None:
            raise ValueError("Prepared Work effect lacks its exact item identity")
        if prepared.command is not None:
            command = prepared.command
            if isinstance(command.data, CompleteWorkItem):
                decide_complete_work_item(command.data, self.context.snapshot().work)
                if prepared.files or self.context.code_claim_id is not None:
                    resources = await self.context.work_result_files(
                        prepared.files, command.command_id
                    )
                    command = command.model_copy(
                        update={
                            "data": command.data.model_copy(
                                update={
                                    "files": resources,
                                    "title": prepared.title,
                                }
                            )
                        }
                    )
            await self.context.submit(command)
        return (
            self._terminal_view(prepared.work_item_id)
            if prepared.operation in {WorkOperation.COMPLETE, WorkOperation.CANCEL}
            else self._work_item_view(prepared.work_item_id)
        )

    def authorize_owned_effect(
        self, operation: WorkOperation, arguments: JsonObject
    ) -> None:
        """Validate affected identities without submitting a Work command."""
        receiver = arguments.get("context_id", self.context.context_id)
        if receiver != self.context.context_id:
            raise PermissionError("Work Handle receiver belongs to another Context")
        if self.context.code_claim_id is None:
            _require_step_fields(operation, arguments)
        state = self.context.snapshot()
        if operation is not WorkOperation.CREATE:
            item = state.work.require(
                WorkItemId(_required_text(arguments, "work_item_id"))
            )
            if item.context_id != self.context.context_id:
                raise PermissionError("Work operation targets another Context")

    async def execute(
        self, operation: WorkOperation, arguments: JsonObject
    ) -> JsonValue:
        if operation is WorkOperation.LIST:
            return self._list_work(arguments)
        if operation is WorkOperation.VIEW:
            return self._view_work(arguments)
        self.authorize_owned_effect(operation, arguments)
        if operation is WorkOperation.UPDATE:
            self._reject_claim_that_drops_required_tokens(arguments)
        if operation is WorkOperation.CANCEL and self._work_item_has_ended(arguments):
            return self._terminal_view(
                WorkItemId(_required_text(arguments, "work_item_id"))
            )
        command = self._work_command(operation, arguments)
        await self.context.submit(command)
        work_item_id = (
            command.data.work_item_id
            if isinstance(command.data, CreateWorkItem)
            else WorkItemId(_required_text(arguments, "work_item_id"))
        )
        return (
            self._terminal_view(work_item_id)
            if operation in {WorkOperation.COMPLETE, WorkOperation.CANCEL}
            else self._work_item_view(work_item_id)
        )

    def _terminal_view(self, work_item_id: WorkItemId) -> JsonObject:
        return {
            **self._work_item_view(work_item_id),
            "active_subscriptions": _JSON_VALUE.validate_python(
                [
                    row.model_dump(mode="json")
                    for row in active_agent_subscriptions(self.context.snapshot())
                ]
            ),
        }

    def _work_item_has_ended(self, arguments: JsonObject) -> bool:
        raw_work_item_id = arguments.get("work_item_id")
        if not isinstance(raw_work_item_id, str) or not raw_work_item_id:
            return False
        item = self.context.snapshot().work.get(WorkItemId(raw_work_item_id))
        return (
            item is not None
            and item.context_id == self.context.context_id
            and item.phase in {WorkPhase.COMPLETED, WorkPhase.CANCELLED}
        )

    def _declared_wait(self, arguments: JsonObject) -> WorkWait | None:
        """What an update says the work waits for, unless that has ended."""

        target = _optional_text(arguments, "waiting_for")
        if target is None:
            return None
        state = self.context.snapshot()
        wait = work_wait_for(state, target)
        if wait is None:
            raise ValueError(
                "waiting_for names nothing this Agent holds: pass a "
                "card, a sent message, an Operation, a WorkItem or its id"
            )
        return None if work_wait_ended(state, wait) else wait

    def _only_declares_an_ended_wait(
        self, operation: WorkOperation, arguments: JsonObject
    ) -> bool:
        return (
            operation is WorkOperation.UPDATE
            and arguments.get("waiting_for") is not None
            and all(
                arguments.get(field) is None
                for field in ("goal", "done_when", "progress")
            )
            and self._declared_wait(arguments) is None
        )

    def _reject_claim_that_drops_required_tokens(self, arguments: JsonObject) -> None:
        if self.context.origin_run_id is None:
            # Code works for its Context; no Run goal binds the claim.
            return
        raw_done_when = arguments.get("done_when")
        new_claim = _claim_text(raw_done_when)
        if not new_claim:
            return
        work_item_id = WorkItemId(_required_text(arguments, "work_item_id"))
        state = self.context.snapshot()
        item = state.work.require(work_item_id)
        if item.done_when is None:
            return
        run_goal = run_by_id(state, self.context.origin_run_id).driver.description
        dropped = dropped_required_goal_tokens(
            old_claim=_claim_text(item.done_when),
            new_claim=new_claim,
            task_goal=f"{run_goal}\n{item.goal}",
        )
        if dropped:
            raise DoneWhenDropsGoalTokens(
                work_item_id=work_item_id, dropped=tuple(dropped)
            )

    def _created_work_item_id(self) -> WorkItemId:
        """The WorkItem this create Operation owns, in the form already recorded."""

        short, legacy = work_item_id_forms(str(self.context.operation_id))
        recorded = self.context.snapshot().work.get(legacy)
        return legacy if recorded is not None else short

    def _work_command(self, operation: WorkOperation, arguments: JsonObject) -> Command:
        self.authorize_owned_effect(operation, arguments)
        command_id = self.context.command_id(operation.value)
        occurred_at = self.context.clock()
        message_id = derive_message_id(command_id, 0)
        work_item_id = WorkItemId(
            _required_text(arguments, "work_item_id")
            if operation is not WorkOperation.CREATE
            else self._created_work_item_id()
        )
        data: object
        name = {
            WorkOperation.CREATE: CREATE_WORK,
            WorkOperation.START: START_WORK,
            WorkOperation.UPDATE: UPDATE_WORK,
            WorkOperation.COMPLETE: COMPLETE_WORK,
            WorkOperation.CANCEL: CANCEL_WORK,
        }.get(operation)
        if name is None:
            raise ValueError(f"Unsupported Work operation: {operation.value!r}")
        if operation is WorkOperation.CREATE:
            initial_refs = _required_message_ids(arguments, "initial_refs")
            if self.context.code_claim_id is not None:
                initial_refs = tuple(dict.fromkeys(initial_refs))
            data = CreateWorkItem(
                work_item_id=work_item_id,
                context_id=self.context.context_id,
                run_id=self.context.origin_run_id,
                step_id=self.context.origin_step_id,
                goal=_required_text(arguments, "goal"),
                done_when=validate_claim(arguments.get("done_when")),
                initial_refs=initial_refs,
                origin=WorkItemOrigin.AGENT,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.START:
            data = StartWorkItem(
                run_id=self.context.origin_run_id,
                step_id=self.context.origin_step_id,
                work_item_id=work_item_id,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.UPDATE:
            data = UpdateWorkItem(
                run_id=self.context.origin_run_id,
                step_id=self.context.origin_step_id,
                work_item_id=work_item_id,
                goal=(str(arguments["goal"]) if "goal" in arguments else None),
                done_when=(
                    validate_claim(arguments.get("done_when"))
                    if "done_when" in arguments
                    else None
                ),
                waiting_for=self._declared_wait(arguments),
                progress=_optional_text(arguments, "progress"),
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.COMPLETE:
            returned = arguments.get("result")
            data = CompleteWorkItem(
                run_id=self.context.origin_run_id,
                step_id=self.context.origin_step_id,
                work_item_id=work_item_id,
                returned=None
                if returned is None
                else WorkReturn.model_validate(returned),
                sources=self.context.source_versions,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        else:
            data = CancelWorkItem(
                run_id=self.context.origin_run_id,
                step_id=self.context.origin_step_id,
                work_item_id=work_item_id,
                reason=WorkCancellationReason.REQUESTED,
                result=WorkCancellationOutcome(
                    str(arguments.get("result") or WorkCancellationOutcome.ABANDONED)
                ),
                note=_optional_text(arguments, "note"),
                message_id=message_id,
                occurred_at=occurred_at,
            )
        return Command(
            command_id=command_id,
            name=name,
            data=data,
        )

    def _list_work(self, arguments: JsonObject) -> JsonObject:
        phase = str(arguments.get("phase") or "")
        include_terminal = bool(arguments.get("include_terminal", False))
        return self._list_work_filtered(phase, include_terminal=include_terminal)

    def _list_work_filtered(self, phase: str, *, include_terminal: bool) -> JsonObject:
        work = self.context.snapshot().work
        candidates = (
            tuple(
                item
                for item in work.items
                if item.context_id == self.context.context_id
            )
            if include_terminal
            else work.open_items(self.context.context_id)
        )
        items: list[JsonValue] = [
            self._work_item_view(item.work_item_id)
            for item in candidates
            if not phase or item.phase.value == phase
        ]
        return {"items": items}

    def _view_work(self, arguments: JsonObject) -> JsonObject:
        return self._work_item_view(
            WorkItemId(_required_text(arguments, "work_item_id"))
        )

    def _work_item_view(self, work_item_id: WorkItemId) -> JsonObject:
        snapshot = self.context.snapshot()
        state = snapshot.work
        item = state.require(work_item_id)
        if item.context_id != self.context.context_id:
            raise PermissionError(
                "WorkItem is not owned by the calling Context; "
                f"work_item_id={work_item_id!r} owner={item.context_id!r}"
            )
        return project_work_item_handle_data(
            state,
            item.work_item_id,
            user_timezone=self.context.user_timezone,
            ref_locations=work_ref_locations(
                snapshot,
                (ref.message_id for ref in item.refs if ref.message_id),
            ),
            operations=snapshot.operations,
            results=work_results(snapshot),
        )


def _require_step_fields(operation: WorkOperation, arguments: JsonObject) -> None:
    """Refuse the fields only code may state."""

    code_only = {
        WorkOperation.UPDATE: {"waiting_for", "progress"},
        WorkOperation.COMPLETE: {"result"},
    }
    stated = sorted(arguments.keys() & code_only.get(operation, set()))
    if stated:
        raise OperationRefused(
            f"{', '.join(stated)} can be stated only by code that runs in the "
            "background, so the WorkItem is unchanged.",
            details={"fields": list(stated)},
        )


def _claim_text(value: object) -> str:
    """Join done_when clauses for the path-token revision check."""

    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list | tuple):
        return " ".join(str(item) for item in value)
    return ""


def _required_text(arguments: JsonObject, field: str) -> str:
    value = arguments.get(field)
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized:
        raise ValueError(
            "Run-owned operation requires non-empty text; "
            f"field={field!r} value={value!r}"
        )
    return normalized


def _optional_text(arguments: JsonObject, field: str) -> str | None:
    """Read one optional text argument, treating blank text as absent."""
    value = arguments.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise OperationRefused(
            f"{field} must be a string.",
            details={"field": field, "actual_type": type(value).__name__},
        )
    normalized = value.strip()
    if not normalized:
        return None
    return normalized


def _required_message_ids(arguments: JsonObject, field: str) -> tuple[MessageId, ...]:
    """Read one required list of Message ids; an absent field is never empty."""

    if field not in arguments:
        raise ValueError(
            f"Run-owned operation requires the argument {field!r}; it is never "
            f"defaulted to an empty list; arguments={sorted(arguments)!r}"
        )
    value = arguments[field]
    if not isinstance(value, list | tuple):
        raise ValueError(f"Message refs must be a list; value={value!r}")
    return tuple(MessageId(str(item)) for item in value)
