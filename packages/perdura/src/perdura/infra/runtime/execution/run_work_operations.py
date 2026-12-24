"""Native Context Work operations executed inside the admitted source guard."""

from collections.abc import Callable
from functools import partial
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
from perdura.kernel.context.observation_rows import active_agent_subscriptions
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import WORK_ITEM
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    START_WORK,
    UPDATE_WORK,
)
from perdura.kernel.context.work.item_rows import require_completable, require_item
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
    UpdateWorkItem,
    WorkCancellationReason,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.projection import work_item_handle_data
from perdura.kernel.context.work.publications import PublicationFile
from perdura.kernel.context.work.records import WorkReturn, WorkWait
from perdura.kernel.context.work.wait_rows import wait_ended, wait_for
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
from pydantic import BaseModel, ConfigDict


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
    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        """Ask the rows of the Context this call belongs to."""
        ...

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
            work_item_id_forms(str(self.context.operation_id))[0]
            if operation is WorkOperation.CREATE
            else WorkItemId(_required_text(arguments, "work_item_id"))
            if operation is not WorkOperation.LIST
            else None
        )
        if item_id is not None and operation is not WorkOperation.CREATE:
            await self.context.read(partial(require_item, work_item_id=item_id))
        command = None
        if item_id is not None and operation is not WorkOperation.VIEW:
            command = await self._work_command(operation, item_id, arguments)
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
            return await self.context.read(
                partial(
                    _listed,
                    phase=prepared.phase,
                    include_terminal=prepared.include_terminal,
                )
            )
        if prepared.work_item_id is None:
            raise ValueError("Prepared Work effect lacks its exact item identity")
        if prepared.command is not None:
            command = prepared.command
            if isinstance(command.data, CompleteWorkItem):
                # Registering the files is already an effect, so a completion
                # that cannot happen is refused before it.
                await self.context.read(partial(require_completable, data=command.data))
                resources = await self.context.work_result_files(
                    prepared.files, command.command_id
                )
                command = command.model_copy(
                    update={
                        "data": command.data.model_copy(
                            update={"files": resources, "title": prepared.title}
                        )
                    }
                )
            await self.context.submit(command)
        return await self.context.read(
            partial(
                _viewed,
                work_item_id=prepared.work_item_id,
                ended=prepared.operation
                in {WorkOperation.COMPLETE, WorkOperation.CANCEL},
            )
        )

    async def _work_command(
        self, operation: WorkOperation, work_item_id: WorkItemId, arguments: JsonObject
    ) -> Command | None:
        """The Command of this call, or None when what it asks for already holds."""

        waiting_for = _optional_text(arguments, "waiting_for")
        if operation is WorkOperation.CANCEL:
            item = await self.context.read(
                partial(require_item, work_item_id=work_item_id)
            )
            if item.phase.is_terminal:
                return None
        wait = (
            None
            if operation is not WorkOperation.UPDATE or waiting_for is None
            else await self.context.read(partial(_open_wait, target_id=waiting_for))
        )
        if (
            operation is WorkOperation.UPDATE
            and waiting_for is not None
            and wait is None
            and all(
                arguments.get(field) is None
                for field in ("goal", "done_when", "progress")
            )
        ):
            return None
        command_id = self.context.command_id(operation.value)
        occurred_at = self.context.clock()
        message_id = derive_message_id(command_id, 0)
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
            data = CreateWorkItem(
                work_item_id=work_item_id,
                context_id=self.context.context_id,
                goal=_required_text(arguments, "goal"),
                done_when=validate_claim(arguments.get("done_when")),
                initial_refs=tuple(
                    dict.fromkeys(_required_message_ids(arguments, "initial_refs"))
                ),
                origin=WorkItemOrigin.AGENT,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.START:
            data = StartWorkItem(
                work_item_id=work_item_id,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.UPDATE:
            data = UpdateWorkItem(
                work_item_id=work_item_id,
                goal=(str(arguments["goal"]) if "goal" in arguments else None),
                done_when=(
                    validate_claim(arguments.get("done_when"))
                    if "done_when" in arguments
                    else None
                ),
                waiting_for=wait,
                progress=_optional_text(arguments, "progress"),
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.COMPLETE:
            returned = arguments.get("result")
            data = CompleteWorkItem(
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


def _listed(rows: ContextRows, *, phase: str, include_terminal: bool) -> JsonObject:
    items = (
        rows.all(WORK_ITEM) if include_terminal else rows.where(WORK_ITEM, "live", "1")
    )
    return {
        "items": [
            work_item_handle_data(rows, item)
            for item in items
            if not phase or item.phase.value == phase
        ]
    }


def _viewed(rows: ContextRows, *, work_item_id: WorkItemId, ended: bool) -> JsonObject:
    view = work_item_handle_data(rows, require_item(rows, work_item_id))
    if ended:
        view["active_subscriptions"] = [
            row.model_dump(mode="json") for row in active_agent_subscriptions(rows)
        ]
    return view


def _open_wait(rows: ContextRows, *, target_id: str) -> WorkWait | None:
    """What an update says the work waits for, unless that has ended."""

    wait = wait_for(rows, target_id)
    if wait is None:
        raise ValueError(
            "waiting_for names nothing this Agent holds: pass a "
            "card, a sent message, an Operation, a WorkItem or its id"
        )
    return None if wait_ended(rows, wait) else wait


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
