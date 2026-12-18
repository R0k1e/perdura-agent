"""Native Context Work operations executed inside the admitted source guard."""

import json
from collections.abc import Callable
from typing import Protocol

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import CONTEXT_CREATION_OPERATIONS
from perdura.abi.execution.done_when import CelCondition
from perdura.abi.execution.run_owned_operations import (
    WorkCancellationOutcome,
    WorkOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.work_claim import validate_claim
from perdura.abi.execution.work_operations import WorkRequest, require_work_request
from perdura.abi.json import JsonObject, JsonValue, validate_json_object_projection
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventSubscriptionStatus,
    SpawnActionSpec,
    SubscriptionId,
)
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.temporal import admit_duration_seconds
from perdura.abi.tool.handle_ready import ContextGoalIdentity
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.events.spawn import retained_spawn_identity
from perdura.kernel.context.observation import active_agent_subscriptions
from perdura.kernel.context.scheduling.models import (
    ScheduleId,
    SchedulePhase,
    WorkDeadlineTarget,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.claim_revision import dropped_required_goal_tokens
from perdura.kernel.context.work.commands import (
    CANCEL_WORK,
    COMPLETE_WORK,
    CREATE_WORK,
    REGISTER_WORK_WAIT,
    START_WORK,
    UPDATE_WORK,
    WITHDRAW_WORK_WAIT,
)
from perdura.kernel.context.work.decisions import decide_complete_work_item
from perdura.kernel.context.work.identity import derive_work_wait_withdrawal_command_id
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    RegisterWorkWait,
    StartWorkItem,
    UpdateWorkItem,
    WithdrawWorkWait,
    WorkCancellationReason,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.projection import project_work_item_handle_data
from perdura.kernel.context.work.publications import PublicationFile
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.context.work.refusal_sentences import phase_refusal_sentence
from perdura.kernel.context.work.state import WorkRefusal
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageMatch,
    MessageWorkWait,
    OperationWorkWait,
    WorkWait,
    awaited_handle_match,
    operation_handle_wait,
    subscription_handle_wait,
)
from perdura.kernel.context.work.wait_decisions import pending_work_deadline
from perdura.kernel.context.work.wait_render import render_work_wait
from perdura.kernel.context.work_ref_locations import work_ref_locations
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id, work_item_id_forms
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.context_goal_completion import (
    context_goal_readiness_message_id,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY, decode_handle_ready
from perdura.kernel.operation.handle_terminal_command import handle_public_identity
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

_WORK_WAIT = TypeAdapter(WorkWait)
_JSON_VALUE = TypeAdapter(JsonValue)


class PreparedWorkOperation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation: WorkOperation
    work_item_id: WorkItemId | None = None
    command: Command | None = None
    phase: str = ""
    include_terminal: bool = False
    replaced_wait: str = ""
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


class GoalWaitContexts(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...


class GoalWaitServices(Protocol):
    @property
    def instance_state(self) -> Callable[[], InstanceState]: ...


class RunWorkOperationContext(RunMessageContext, Protocol):
    @property
    def contexts(self) -> GoalWaitContexts: ...
    @property
    def services(self) -> GoalWaitServices: ...

    @property
    def operation_id(self) -> OperationId: ...

    async def subscription_spawn_history(
        self, subscription_id: SubscriptionId, limit: int
    ) -> JsonValue: ...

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
        replaced_wait = ""
        if operation is WorkOperation.WITHDRAW_WAIT:
            command = self._withdraw_work_wait_command(arguments)
        elif operation not in {WorkOperation.LIST, WorkOperation.VIEW}:
            if operation is WorkOperation.UPDATE:
                self._reject_claim_that_drops_required_tokens(arguments)
            if not (
                operation is WorkOperation.CANCEL
                and self._work_item_has_ended(arguments)
            ):
                if operation is WorkOperation.REGISTER_WAIT:
                    replaced_wait = self._held_wait_display(arguments)
                command = await self._goal_wait_command(
                    self._work_command(operation, arguments)
                )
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
                replaced_wait=replaced_wait,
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
                if prepared.files:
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
        view = (
            self._terminal_view(prepared.work_item_id)
            if prepared.operation in {WorkOperation.COMPLETE, WorkOperation.CANCEL}
            else self._work_item_view(prepared.work_item_id)
        )
        if not prepared.replaced_wait:
            return view
        return {
            **view,
            "active_wait_display": (
                f"{view.get('active_wait_display', '')}; replaced {prepared.replaced_wait}"
            ),
        }

    def authorize_owned_effect(
        self, operation: WorkOperation, arguments: JsonObject
    ) -> None:
        """Validate affected identities without submitting a Work command."""
        receiver = arguments.get("context_id", self.context.context_id)
        if receiver != self.context.context_id:
            raise PermissionError("Work Handle receiver belongs to another Context")
        state = self.context.snapshot()
        if operation is not WorkOperation.CREATE:
            item = state.work.require(
                WorkItemId(_required_text(arguments, "work_item_id"))
            )
            if item.context_id != self.context.context_id:
                raise PermissionError("Work operation targets another Context")
        if operation is WorkOperation.REGISTER_WAIT:
            self._registered_wait(arguments, occurred_at=self.context.clock())

    async def execute(
        self, operation: WorkOperation, arguments: JsonObject
    ) -> JsonValue:
        if operation is WorkOperation.LIST:
            return self._list_work(arguments)
        if operation is WorkOperation.VIEW:
            return self._view_work(arguments)
        self.authorize_owned_effect(operation, arguments)
        if operation is WorkOperation.WITHDRAW_WAIT:
            return await self._withdraw_work_wait(arguments)
        if operation is WorkOperation.UPDATE:
            self._reject_claim_that_drops_required_tokens(arguments)
        if operation is WorkOperation.CANCEL and self._work_item_has_ended(arguments):
            return self._terminal_view(
                WorkItemId(_required_text(arguments, "work_item_id"))
            )
        replaced_wait = (
            self._held_wait_display(arguments)
            if operation is WorkOperation.REGISTER_WAIT
            else ""
        )
        command = await self._goal_wait_command(
            self._work_command(operation, arguments)
        )
        await self.context.submit(command)
        work_item_id = (
            command.data.work_item_id
            if isinstance(command.data, CreateWorkItem)
            else WorkItemId(_required_text(arguments, "work_item_id"))
        )
        view = (
            self._terminal_view(work_item_id)
            if operation in {WorkOperation.COMPLETE, WorkOperation.CANCEL}
            else self._work_item_view(work_item_id)
        )
        if not replaced_wait:
            return view
        return {
            **view,
            "active_wait_display": (
                f"{view.get('active_wait_display', '')}; replaced {replaced_wait}"
            ),
        }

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

    def _held_wait_display(self, arguments: JsonObject) -> str:
        snapshot = self.context.snapshot()
        item = snapshot.work.require(
            WorkItemId(_required_text(arguments, "work_item_id"))
        )
        if item.active_wait is None:
            return ""
        return render_work_wait(
            item.active_wait.wait,
            user_timezone=self.context.user_timezone,
            operations=snapshot.operations,
        )

    async def _withdraw_work_wait(self, arguments: JsonObject) -> JsonValue:
        command = self._withdraw_work_wait_command(arguments)
        if command is not None:
            await self.context.submit(command)
        return self._work_item_view(
            WorkItemId(_required_text(arguments, "work_item_id"))
        )

    def _withdraw_work_wait_command(self, arguments: JsonObject) -> Command | None:
        work_item_id = WorkItemId(_required_text(arguments, "work_item_id"))
        state = self.context.snapshot()
        item = state.work.require(work_item_id)
        if item.context_id != self.context.context_id:
            raise ValueError(
                "RunWorkOperations._withdraw_work_wait: owner mismatch; "
                f"work_item_id={work_item_id!r} expected_context_id={self.context.context_id!r} "
                f"actual_context_id={item.context_id!r}"
            )
        if item.phase is not WorkPhase.ACTIVE:
            raise WorkRefusal(
                "Only active work may withdraw a wait",
                agent_sentence=phase_refusal_sentence(
                    "withdraw", item.goal, item.phase
                ),
                phase=item.phase,
                trigger="withdraw",
                allowed_triggers=("start",)
                if item.phase in {WorkPhase.READY, WorkPhase.COMPLETED}
                else (),
            )
        active_wait = item.active_wait
        if active_wait is None:
            return None
        command_id = derive_work_wait_withdrawal_command_id(active_wait.registration_id)
        deadline_cancel_message_id = (
            derive_message_id(command_id, 1)
            if pending_work_deadline(item, state.schedules) is not None
            else None
        )
        return Command(
            command_id=command_id,
            name=WITHDRAW_WORK_WAIT,
            data=WithdrawWorkWait(
                work_item_id=work_item_id,
                registration_id=active_wait.registration_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=self.context.clock(),
                deadline_cancel_message_id=deadline_cancel_message_id,
            ),
        )

    def _reject_claim_that_drops_required_tokens(self, arguments: JsonObject) -> None:
        raw_done_when = arguments.get("done_when")
        new_claim = _claim_text(raw_done_when)
        if not new_claim:
            return
        work_item_id = WorkItemId(_required_text(arguments, "work_item_id"))
        state = self.context.snapshot()
        item = state.work.require(work_item_id)
        if item.done_when is None:
            return
        run_goal = state.run(self.context.run_id).driver.description
        dropped = dropped_required_goal_tokens(
            old_claim=_claim_text(item.done_when),
            new_claim=new_claim,
            task_goal=f"{run_goal}\n{item.goal}",
        )
        if dropped:
            raise DoneWhenDropsGoalTokens(
                work_item_id=work_item_id, dropped=tuple(dropped)
            )

    async def _goal_wait_command(self, command: Command) -> Command:
        """Bind an Agent wait to its current goal, rather than its first result."""
        data = command.data
        if not isinstance(data, RegisterWorkWait) or not isinstance(
            data.wait, OperationWorkWait
        ):
            return command
        parent = self.context.snapshot()
        operations = tuple(
            parent.operations.require(key) for key in data.wait.operation_ids
        )
        if not any(
            record.request.name in CONTEXT_CREATION_OPERATIONS for record in operations
        ):
            return command
        matches: list[MessageMatch] = []
        for record in operations:
            if record.request.name not in CONTEXT_CREATION_OPERATIONS:
                matches.append(
                    awaited_handle_match(
                        record.operation_id, handle_public_identity(record)
                    )
                )
                continue
            source = (record.context_id, record.run_id, record.operation_id)
            entry = next(
                (
                    entry
                    for entry in self.context.services.instance_state().contexts.entries
                    if entry.intent.source_operation_identity == source
                ),
                None,
            )
            if entry is None:
                raise ValueError("The Agent's goal is no longer available for waiting.")
            # Capture the readiness already known before reading the child. If
            # it settles during this read, the exact outcome selects that new
            # readiness, even when delivery precedes registration.
            previous = [
                str(frame.message_id)
                for frame in parent.inbox.frames_named(HANDLE_READY)
                if decode_handle_ready(
                    frame.payload, schema_version=frame.schema_version
                ).operation_id
                == record.operation_id
            ]
            child = await self.context.contexts.snapshot(entry.intent.context_id)
            previous.extend(
                str(
                    context_goal_readiness_message_id(record, run.transition_message_id)
                )
                for run in child.runs
                if run.settled_at is not None and run.transition_message_id is not None
            )
            match = awaited_handle_match(
                record.operation_id,
                ContextGoalIdentity(context_id=entry.intent.context_id),
            )
            condition = match.cel_condition
            if condition is None:
                raise ValueError("An Agent wait requires a readiness condition")
            outcome = child.record.goal_outcome
            if outcome is not None and _posted_since(child, outcome.occurred_at):
                # A Message posted to the child after that outcome reopens it,
                # and the child may not have taken it yet: the wait is for the
                # outcome that follows, not the one already told.
                outcome = None
            selection = (
                "message.meta.message_id == "
                + json.dumps(
                    str(context_goal_readiness_message_id(record, outcome.message_id))
                )
                if outcome is not None
                else "!(message.meta.message_id in " + json.dumps(previous) + ")"
            )
            matches.append(
                match.model_copy(
                    update={
                        "cel_condition": CelCondition(
                            expression=condition.expression + " && " + selection
                        )
                    }
                )
            )
        wait = MessageWorkWait(
            matches=tuple(matches), deadline_at=data.wait.deadline_at
        )
        return command.model_copy(
            update={"data": data.model_copy(update={"wait": wait})}
        )

    def _registered_wait(
        self, arguments: JsonObject, *, occurred_at: OccurredAt
    ) -> WorkWait:
        relative_deadline = self._relative_deadline(arguments, occurred_at=occurred_at)
        awaited = arguments.get("awaited_operation_ids")
        awaited_subscriptions = arguments.get("awaited_subscription_ids")
        if awaited is not None and awaited_subscriptions is not None:
            raise ValueError(
                "RunWorkOperations: a wait names either Operation "
                "Handles or Event subscriptions, not both"
            )
        if awaited_subscriptions is not None:
            if not isinstance(awaited_subscriptions, list) or not awaited_subscriptions:
                raise ValueError(
                    "RunWorkOperations: awaited_subscription_ids must be "
                    "a non-empty list"
                )
            subscription_ids = tuple(
                SubscriptionId(str(value)) for value in awaited_subscriptions
            )
            if len(frozenset(subscription_ids)) != len(subscription_ids):
                raise ValueError(
                    "RunWorkOperations: each awaited subscription must be unique"
                )
            state = self.context.snapshot()
            identities = []
            for subscription_id in subscription_ids:
                record = state.events.get(subscription_id)
                if record is None:
                    raise OperationRefused(
                        "wait: the awaited Event subscription does not exist.",
                        details={"subscription_id": str(subscription_id)},
                    )
                if record.subscription.owner_context_id != self.context.context_id:
                    raise OperationRefused(
                        "wait: the awaited Event subscription belongs to another "
                        "Context, so this Context cannot wait on it.",
                        details={
                            "subscription_id": str(subscription_id),
                            "owner_context_id": str(
                                record.subscription.owner_context_id
                            ),
                        },
                    )
                if isinstance(record.subscription.action, SpawnActionSpec):
                    raise OperationRefused(
                        "A spawn subscription cannot be waited on: a run that "
                        "succeeds delivers no item. A subscription with a msg "
                        "action, or a timeout, can be waited on."
                    )
                if record.status is not EventSubscriptionStatus.ACTIVE:
                    raise ValueError(
                        "This subscription has ended and cannot fire again. "
                        "Wait on another active subscription, subscribe a new "
                        "source, or continue without this wait."
                    )
                identities.append(
                    (
                        str(subscription_id),
                        None,
                    )
                )
            raw_deadline_at = arguments.get("deadline_at")
            if raw_deadline_at is not None and relative_deadline is not None:
                raise ValueError(
                    "RunWorkOperations: a wait names an absolute "
                    "deadline_at or a relative timeout_seconds, not both"
                )
            if raw_deadline_at is not None and not isinstance(
                raw_deadline_at, int | float
            ):
                raise ValueError("RunWorkOperations: deadline_at must be a number")
            deadline_at = (
                OccurredAt(float(raw_deadline_at))
                if raw_deadline_at is not None
                else relative_deadline
            )
            return subscription_handle_wait(tuple(identities), deadline_at=deadline_at)
        if awaited is None:
            if arguments.get("wait") is None and relative_deadline is not None:
                return DeadlineWorkWait(due_at=relative_deadline)
            wait = _WORK_WAIT.validate_python(arguments.get("wait"))
            if relative_deadline is None:
                return wait
            if not isinstance(wait, MessageWorkWait):
                raise ValueError(
                    "RunWorkOperations: a relative timeout bounds a "
                    "Handle wait, a message wait or stands alone; "
                    f"wait_kind={wait.kind.value!r}"
                )
            return wait.model_copy(update={"deadline_at": relative_deadline})
        if not isinstance(awaited, list) or not awaited:
            raise ValueError(
                "RunWorkOperations: awaited_operation_ids must be a "
                "non-empty list; a wait over no Handle would be satisfied by "
                "nothing arriving, which is never what a caller meant; "
                f"got={awaited!r}"
            )
        operation_ids = tuple(OperationId(str(value)) for value in awaited)
        if len(frozenset(operation_ids)) != len(operation_ids):
            raise OperationRefused(
                "wait: each awaited Handle is matched by its own readiness, so "
                "one Handle cannot be awaited twice in one wait.",
                details={"operation_ids": [str(value) for value in operation_ids]},
            )
        raw_deadline_at = arguments.get("deadline_at")
        if raw_deadline_at is not None and relative_deadline is not None:
            raise OperationRefused(
                "wait: a wait names an absolute deadline_at or a relative "
                "timeout_seconds, not both.",
                details={"operation_ids": [str(value) for value in operation_ids]},
            )
        if raw_deadline_at is not None and not isinstance(raw_deadline_at, int | float):
            raise OperationRefused(
                "wait: deadline_at must be a number.",
                details={
                    "given_type": type(raw_deadline_at).__qualname__,
                    "operation_ids": [str(value) for value in operation_ids],
                },
            )
        deadline_at = (
            OccurredAt(float(raw_deadline_at))
            if raw_deadline_at is not None
            else relative_deadline
        )
        for operation_id in operation_ids:
            self._validate_awaited_handle(operation_id)
        return operation_handle_wait(operation_ids, deadline_at=deadline_at)

    @staticmethod
    def _relative_deadline(
        arguments: JsonObject, *, occurred_at: OccurredAt
    ) -> OccurredAt | None:
        raw = arguments.get("timeout_seconds")
        if raw is None:
            return None
        timeout = admit_duration_seconds(raw, parameter="timeout_seconds")
        return OccurredAt(float(occurred_at) + timeout)

    def _validate_awaited_handle(self, operation_id: OperationId) -> None:
        state = self.context.snapshot()
        operation = state.operations.get(operation_id)
        if operation is None:
            raise OperationRefused(
                "wait: the awaited Handle names no operation this Context recorded.",
                details={
                    "context_id": str(self.context.context_id),
                    "operation_id": str(operation_id),
                    "run_id": str(self.context.run_id),
                },
            )
        if operation.context_id != self.context.context_id:
            raise PermissionError("Awaited Handle belongs to another Context")
        if operation.run_id is None:
            if retained_spawn_identity(state.events, operation) is not None:
                return
            raise PermissionError("Awaited Handle has no exact subscription owner")
        owner = self.context.snapshot().run(operation.run_id)
        step_id = self.context.snapshot().operations.origin_step_id(operation)
        if (
            step_id is not None
            and self.context.snapshot().step(step_id).run_id != owner.invocation.run_id
        ):
            raise PermissionError(
                "Awaited Handle has contradictory Run and Step provenance"
            )
        identity = handle_public_identity(operation)
        if (
            identity is not None
            or operation.request.name in CONTEXT_CREATION_OPERATIONS
        ):
            # agents.create produces the Context Handle. Its target identity
            # is admitted by provisioning and is absent from the source request;
            # Context goal completion settles the creator Operation.
            return
        raise OperationRefused(
            "wait: the awaited operation was not started through a Handle, so "
            "there is no Handle to wait on.",
            details={
                "context_id": str(self.context.context_id),
                "operation_id": str(operation_id),
                "operation": operation.request.name,
                "run_id": str(self.context.run_id),
            },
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
            WorkOperation.REGISTER_WAIT: REGISTER_WORK_WAIT,
        }.get(operation)
        if name is None:
            raise ValueError(f"Unsupported Work operation: {operation.value!r}")
        if operation is WorkOperation.CREATE:
            initial_refs = _required_message_ids(arguments, "initial_refs")
            data = CreateWorkItem(
                work_item_id=work_item_id,
                context_id=self.context.context_id,
                run_id=self.context.run_id,
                step_id=self.context.step_id,
                goal=_required_text(arguments, "goal"),
                done_when=validate_claim(arguments.get("done_when")),
                initial_refs=initial_refs,
                origin=WorkItemOrigin.AGENT,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.START:
            data = StartWorkItem(
                run_id=self.context.run_id,
                step_id=self.context.step_id,
                work_item_id=work_item_id,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.UPDATE:
            data = UpdateWorkItem(
                run_id=self.context.run_id,
                step_id=self.context.step_id,
                work_item_id=work_item_id,
                goal=(str(arguments["goal"]) if "goal" in arguments else None),
                done_when=(
                    validate_claim(arguments.get("done_when"))
                    if "done_when" in arguments
                    else None
                ),
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.COMPLETE:
            data = CompleteWorkItem(
                run_id=self.context.run_id,
                step_id=self.context.step_id,
                work_item_id=work_item_id,
                message_id=message_id,
                occurred_at=occurred_at,
            )
        elif operation is WorkOperation.CANCEL:
            data = CancelWorkItem(
                run_id=self.context.run_id,
                step_id=self.context.step_id,
                work_item_id=work_item_id,
                reason=WorkCancellationReason.REQUESTED,
                result=WorkCancellationOutcome(
                    str(arguments.get("result") or WorkCancellationOutcome.ABANDONED)
                ),
                note=_optional_text(arguments, "note"),
                message_id=message_id,
                occurred_at=occurred_at,
                deadline_cancel_message_id=(
                    derive_message_id(command_id, 1)
                    if self._has_pending_work_deadline(work_item_id)
                    else None
                ),
            )
        else:
            wait = self._registered_wait(arguments, occurred_at=occurred_at)
            has_deadline = isinstance(wait, DeadlineWorkWait) or (
                isinstance(wait, (MessageWorkWait, OperationWorkWait))
                and wait.deadline_at is not None
            )
            data = RegisterWorkWait(
                run_id=self.context.run_id,
                work_item_id=work_item_id,
                wait=wait,
                deadline_schedule_id=(
                    ScheduleId(f"work-deadline:{self.context.operation_id}")
                    if has_deadline
                    else None
                ),
                message_id=message_id,
                occurred_at=occurred_at,
                schedule_message_id=(
                    derive_message_id(command_id, 1) if has_deadline else None
                ),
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
            results=snapshot.results,
        )

    def _has_pending_work_deadline(self, work_item_id: WorkItemId) -> bool:
        schedules = self.context.snapshot().schedules.schedules
        return any(
            schedule.phase is SchedulePhase.PENDING
            and isinstance(schedule.target, WorkDeadlineTarget)
            and schedule.target.work_item_id == work_item_id
            for schedule in schedules
        )


def _posted_since(child: ContextState, since: OccurredAt) -> bool:
    """Whether another endpoint posted the child a Message after `since`.

    Messages are in log order, so only those after `since` are read.
    """

    own = context_endpoint_id(child.record.context_id)
    for message in reversed(child.communication.messages):
        if float(message.occurred_at) <= float(since):
            return False
        if message.sender_endpoint_id != own:
            return True
    return False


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
