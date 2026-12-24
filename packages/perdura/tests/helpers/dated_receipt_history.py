"""Dated receipts over a generated collection of Context stores."""

import asyncio
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from pathlib import Path

from perdura.abi.execution.syscall import StepOperationOrigin
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.provider import ProviderModelMetadata
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.app.receipt_buckets import ReceiptBuckets
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.contracts.dashboard.contexts import (
    DashboardContextApplicationView,
    DashboardWorkspaceFolderView,
)
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.context.current_state import (
    assemble_context_state,
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_COMPLETED, WORK_CREATED
from perdura.kernel.context.work.models import WorkCompleted, WorkCreated
from perdura.kernel.context.work.records import WorkItemDefinition, WorkPhase, WorkState
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.message_log import (
    CommandCommitReceipt,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepSeq,
)

from helpers.communication_state import operator_channel_state, with_messages
from helpers.context_definitions import context_message_registry
from helpers.context_execution import responsible_descriptor
from helpers.long_context_history import MODEL_ID, LongContext, long_context
from helpers.long_context_reads import LongContextStepReads, call_context
from helpers.runtime_context import runtime_context
from helpers.upgraded_history import upgraded_state

DAY = 86_400
FIRST = datetime(2026, 11, 20, tzinfo=UTC).timestamp()
END = FIRST + 3 * DAY
PERSONAL = ContextId("dashboard-probe-personal")
WORKSPACES = tuple(ContextId(f"workspace-{index:02}") for index in range(1, 31))
WORK_NAMES = ("Three days", "Day 1 only", "Day 2 only", "Day 3 only")
SAMPLES = 7
SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("dashboard-read-probe"),
)

PRICES = ModelPrices(
    by_id={
        MODEL_ID: ProviderModelMetadata(
            model_name=MODEL_ID,
            provider="benchmark",
            input_price_per_1m=1,
            cached_input_price_per_1m=1,
            output_price_per_1m=1,
        ),
    }
)


def clock() -> OccurredAt:
    return OccurredAt(END + 3600)


def step_start(run_index: int, step_index: int, step_count: int) -> OccurredAt:
    if run_index == 0:
        day, local_step = divmod(step_index, step_count // 3)
        return OccurredAt(FIRST + day * DAY + 3600 + local_step * 60)
    return OccurredAt(FIRST + (run_index - 1) * DAY + 7200 + step_index * 60)


def dated_workspace(
    base: LongContext, owner: ContextId, step_count: int
) -> tuple[ContextState, tuple[Message, ...]]:
    # Use four settled Runs from the same fixture as the existing Home benchmark.
    template = base.state
    opened_id = MessageId(f"open-{owner}")
    provisioned_id = MessageId(f"provision-{owner}")
    record = template.record.model_copy(
        update={
            "context_id": owner,
            "parent_context_id": PERSONAL,
            "layer": AgentRole.WORKSPACE,
            "title": str(owner),
            "opened_message_id": opened_id,
            "provisioning_message_id": provisioned_id,
            "responsible_endpoint_id": context_endpoint_id(owner),
        }
    )
    parent = ContextRecord(
        context_id=PERSONAL,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Personal",
    )
    configuration = resolve_context(ContextLineage(nodes=(parent, record)))
    channel = operator_channel_state(owner, at=FIRST)
    runs = []
    steps = []
    work_items = []
    facts = [
        Message(
            meta=MessageMeta(
                name=CONTEXT_OPENED, id=opened_id, at=OccurredAt(FIRST), source=SOURCE
            ),
            data=ContextOpened(
                context_id=owner,
                provisioning_message_id=provisioned_id,
                responsible_endpoint_id=context_endpoint_id(owner),
            ),
        )
    ]
    step_starts = {}
    for index, (run, work) in enumerate(
        zip(template.runs[:4], template.work.items[:4], strict=True)
    ):
        run_id = run.invocation.run_id
        first = step_start(index, 0, step_count)
        last = step_start(index, step_count - 1, step_count)
        runs.append(
            run.model_copy(
                update={
                    "invocation": run.invocation.model_copy(
                        update={"context_id": owner}
                    ),
                    "responsible_endpoint_id": context_endpoint_id(owner),
                    "configuration": configuration,
                    "admitted_at": OccurredAt(first - 20),
                    "started_at": OccurredAt(first - 10),
                    "transitioned_at": OccurredAt(last + 55),
                    "settled_at": OccurredAt(last + 55),
                }
            )
        )
        item = work.model_copy(
            update={
                "context_id": owner,
                "goal": WORK_NAMES[index],
                "phase": WorkPhase.COMPLETED,
                "activity_step_ids": run.step_ids,
            }
        )
        work_items.append(item)
        for name, at, payload in (
            (
                WORK_CREATED,
                first - 5,
                WorkCreated(
                    work_item=WorkItemDefinition(
                        work_item_id=item.work_item_id,
                        context_id=owner,
                        goal=item.goal,
                        created_by_run_id=run_id,
                        created_from_step_id=run.step_ids[0],
                        origin=item.origin,
                    ),
                    initial_refs=(),
                ),
            ),
            (
                WORK_COMPLETED,
                last + 50,
                WorkCompleted(
                    work_item_id=item.work_item_id,
                    run_id=run_id,
                    step_id=run.step_ids[-1],
                ),
            ),
        ):
            facts.append(
                Message(
                    meta=MessageMeta(
                        name=name,
                        id=MessageId(f"{run_id}:{name}"),
                        at=OccurredAt(at),
                        source=SOURCE,
                    ),
                    data=payload,
                )
            )
        for step_index, step in enumerate(template.steps_of(run_id)):
            started = step_start(index, step_index, step_count)
            step_starts[step.step_id] = (step.started_at, started)
            steps.append(
                step.model_copy(
                    update={
                        "context_id": owner,
                        "started_at": started,
                        "terminal_at": OccurredAt(started + 50),
                        "work_item_ids": (item.work_item_id,),
                    }
                )
            )

    operations = []
    for operation in template.operations.operations:
        origin = operation.origin
        if (
            not isinstance(origin, StepOperationOrigin)
            or origin.step_id not in step_starts
        ):
            continue
        was, now = step_starts[origin.step_id]
        offset = now - was
        deadline, terminal = operation.deadline_at, operation.terminal_at
        operations.append(
            operation.model_copy(
                update={
                    "context_id": owner,
                    "requested_at": OccurredAt(operation.requested_at + offset),
                    "deadline_at": None
                    if deadline is None
                    else OccurredAt(deadline + offset),
                    "terminal_at": None
                    if terminal is None
                    else OccurredAt(terminal + offset),
                }
            )
        )

    # Message on day 1, answer on day 2, and the final outbound message on day 3.
    messages = []
    for message_index, day, seconds in (
        (1, 0, 3650),
        (5, 0, 3660),
        (6, 1, 3650),
        (3, 2, 3650),
    ):
        message = template.communication.all_messages()[message_index]
        origin = message.origin
        content = message.content
        if isinstance(content, InteractionRequestContent):
            content = content.model_copy(update={"context_id": owner})
        if origin is not None:
            step_id = runs[0].step_ids[-1] if day == 2 else runs[0].step_ids[0]
            origin = origin.model_copy(update={"context_id": owner, "step_id": step_id})
        posted = message.model_copy(
            update={
                "channel_id": operator_channel_id(owner),
                "sender_endpoint_id": dashboard_endpoint_id(owner)
                if origin is None
                else context_endpoint_id(owner),
                "origin": origin,
                "content": content,
                "reply_to": message.reply_to if message_index == 6 else None,
                "occurred_at": OccurredAt(
                    step_start(0, step_count - 1, step_count) + 50
                    if day == 2
                    else FIRST + day * DAY + seconds
                ),
            }
        )
        messages.append(posted)

    ordered_steps = []
    for seq, step in enumerate(sorted(steps, key=lambda step: step.started_at)):
        execution = step.execution
        if execution is None:
            raise ValueError("The dated workload requires settled Steps")
        execution = execution.model_copy(
            update={
                "runtime_context": runtime_context(
                    step_index=seq,
                    context_id=owner,
                    run_id=step.run_id,
                    step_id=step.step_id,
                ),
            }
        )
        ordered_steps.append(
            step.model_copy(update={"seq": StepSeq(seq), "execution": execution})
        )
    latest = ordered_steps[-1]
    head = template.conversation.head
    if head is None:
        raise ValueError("The dated workload requires a conversation head")
    conversation = template.conversation.model_copy(
        update={
            "head": head.model_copy(
                update={
                    "step_id": latest.step_id,
                    "step_seq": latest.seq,
                    "run_id": latest.run_id,
                }
            ),
            "latest_window": latest.retained_turn_window,
        }
    )

    return (
        ContextState(
            record=record,
            work=WorkState(items=tuple(work_items)),
            runs=tuple(runs),
            steps=tuple(ordered_steps),
            conversation=conversation,
            communication=with_messages(channel, tuple(messages)),
            operations=template.operations.model_copy(
                update={"operations": tuple(operations)}
            ),
        ),
        tuple(sorted(facts, key=lambda fact: fact.meta.at)),
    )


class InstanceReads(LongContextStepReads):
    def __init__(self, fixture: LongContext) -> None:
        super().__init__(fixture)
        self.states = {
            PERSONAL: ContextState(
                record=ContextRecord(
                    context_id=PERSONAL,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    instructions="Personal",
                )
            )
        }
        self.logs: dict[ContextId, SQLiteMessageLog] = {}

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return ContextDirectory(
            personal_context_id=PERSONAL,
            entries=tuple(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=owner,
                        parent_context_id=state.record.parent_context_id,
                        layer=state.record.layer,
                        operation_id=OperationId(owner),
                        instructions=state.record.instructions,
                        initial_responsible=responsible_descriptor(owner),
                        initial_declarations=ContextDeclarations(),
                        parent_endpoint=None
                        if owner == PERSONAL
                        else responsible_descriptor(PERSONAL),
                    ),
                    phase=ContextProvisioningPhase.READY,
                    provisioning_message_id=MessageId(f"provision-{owner}"),
                    opened_message_id=MessageId(f"open-{owner}"),
                )
                for owner, state in self.states.items()
            ),
        )

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return self.states[context_id]

    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return self.states[context_id].current_view()

    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[PostedCommunicationMessage, ...]:
        return ()

    async def applications(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        run_id: RunId | None = None,
        *,
        owned_only: bool = False,
    ) -> tuple[DashboardContextApplicationView, ...]:
        return ()

    async def workspace_folder(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardWorkspaceFolderView | None:
        return None

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        return None

    async def command_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        store = self.logs.get(context_id)
        return None if store is None else await store.read_command_receipt(command_id)

    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None:
        return await self.logs[state.record.context_id].read_receipt_work(
            state.log_position
        )

    async def read_receipt_buckets(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptBuckets | None:
        store = self.logs.get(state.record.context_id)
        return (
            ReceiptBuckets()
            if store is None
            else await store.read_receipt_buckets(state.log_position)
        )

    async def receipt_message_positions(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        identities: tuple[MessageId, ...],
    ) -> dict[MessageId, int]:
        return await self.logs[state.record.context_id].message_positions(
            identities, through=state.log_position
        )

    async def read_fact(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.logs[context_id].get(message_id)

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message:
        row = await self.read_fact(context_id, message_id)
        if row is None:
            raise LookupError(message_id)
        return row[2]


class ActivityReads:
    def __init__(self, reads: InstanceReads) -> None:
        self.reads = reads

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return await self.reads.directory(call)

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self.reads.snapshot(call, context_id)

    async def message(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_id: MessageId,
    ) -> PositionedMessage | None:
        return await self.reads.read_fact(context_id, message_id)

    async def named_time_page(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        name: MessageName,
        high_water: LogPosition,
        before: tuple[OccurredAt, LogPosition] | None,
        not_before: OccurredAt | None,
        limit: int,
    ) -> tuple[PositionedMessage, ...]:
        return await self.reads.logs[context_id].read_named_before_time(
            name,
            high_water=high_water,
            before=None
            if before is None
            else MessageTimeKey(occurred_at=before[0], sequence=before[1]),
            not_before=not_before,
            limit=limit,
        )


async def seed(
    root: Path,
    stack: AsyncExitStack,
    steps_per_run: int,
    *,
    owners: tuple[ContextId, ...] = WORKSPACES,
    decision_requests: bool = False,
) -> InstanceReads:
    """Seed one store per owner, optionally with each Step's decision request."""

    fixture = long_context(runs=5, steps_per_run=steps_per_run, messages_per_run=7)
    reads = InstanceReads(fixture)
    definitions = context_message_registry()
    for owner in owners:
        released, facts = dated_workspace(fixture, owner, steps_per_run)
        state = upgraded_state(released)
        if decision_requests:
            kept = {item.origin.run_id for item in state.code_runs.admissions}
            facts = (
                *facts,
                *(
                    message
                    for message in fixture.log.values()
                    if getattr(message.data, "run_id", None) in kept
                ),
            )
        empty = ContextState(
            record=state.record.model_copy(
                update={"opened_message_id": None, "responsible_endpoint_id": None}
            )
        )
        identity = ActorStateOwnerId(owner)
        store = await SQLiteMessageLog.create_exclusive(
            context_store_path(root, owner),
            definitions=definitions,
            scope=MessageScope.CONTEXT,
            owner_id=identity,
            initial_plan=plan_initial_context_state(empty),
        )
        stack.push_async_callback(store.close)
        await store.commit_batch(
            command_id=CommandId("dashboard-probe-history"),
            command_name=CommandName("benchmark.seed"),
            command_fingerprint=CommandFingerprint("a" * 64),
            messages=facts,
            next_state=state,
            state_plan=plan_context_state_commit(
                empty,
                state,
                resulting_position=LogPosition(len(facts)),
                owner_id=identity,
            ),
        )
        reads.logs[owner] = store
        reads.states[owner] = assemble_context_state(await store.read_complete_state())
    return reads


def queries(reads: InstanceReads) -> ContextDashboardQueries:
    return ContextDashboardQueries(
        reads,
        clock=clock,
        result_queries=ContextResultQueries(reads, clock=clock),
        activity_queries=ContextActivityQueries(ActivityReads(reads)),
        read_model_prices=lambda: PRICES,
        receipt_work=reads.read_receipt_work,
        receipt_buckets=reads.read_receipt_buckets,
        receipt_positions=reads.receipt_message_positions,
    )


async def receipts(query: ContextDashboardQueries, bounds: tuple[float, float] | None):
    call = call_context()
    directory = await query.workspaces(call)
    since, until = (0, END + DAY) if bounds is None else bounds
    overview, *workspaces = await asyncio.gather(
        query.receipts_period(call, since=since, until=until),
        *(
            query.workspace_receipts(
                call,
                row.context_id,
                since=None if bounds is None else since,
                until=None if bounds is None else until,
            )
            for row in directory.items
        ),
    )
    return overview, workspaces


async def home(query: ContextDashboardQueries) -> None:
    call = call_context()
    await query.workspaces(call, include_home=True)
    await query.attention(call)
