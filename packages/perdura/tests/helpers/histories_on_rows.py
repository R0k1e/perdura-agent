"""The two histories a read of a Context is asked about, on real stores.

A long one is told to a Context through the Commands the Host sends. A released
one is a store that v0.1.4 wrote, upgraded as a Host upgrades it.
"""

import json
import shutil
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path

from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.observability import StoreBytesView
from perdura.abi.plugin.provider import CostBasis, ModelCompletion
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.instance.generation_upgrade_runner import (
    run_message_log_generation_upgrades,
)
from perdura.infra.persistence.message_log.record_payload import (
    unpack_record_payload,
)
from perdura.infra.persistence.message_log.released_upgrade.retired_work import (
    model_call_turn,
)
from perdura.infra.persistence.message_log.released_upgrade.stored_records import (
    released_owner,
)
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.telemetry.usage_file import OutsideCalls
from perdura.kernel.context.code_run_definitions import (
    CLAIM_CODE_RUN,
    SETTLE_CODE_RUN,
    ClaimCodeRun,
    SettleCodeRun,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunClaim,
    CodeRunId,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
    InferenceAdmission,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, TURN, ContextTransaction
from perdura.kernel.context.work.records import WorkClock, WorkItemRecord, WorkPhase
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.usage import ModelPrices
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.kernel.messaging.message_log import (
    MessageLogPage,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)

from helpers.context_definitions import context_message_registry
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT, SOURCE, ContextStore
from helpers.dated_receipt_history import DAY as DAY_SECONDS
from helpers.dated_receipt_history import FIRST as FIRST_DAY
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.lived_context import LivedContext, open_lived_context
from helpers.python_values import encoded_python_value

RELEASED = Path(__file__).parents[1] / "fixtures/persisted/released_step_work_1"


class HeldInstance(HeldContexts):
    """Held rows as a read of the whole Instance reaches them."""

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self._contexts)


def upgraded_model_calls(*operations: NativeOperationRecord) -> HeldContext:
    """The rows the upgrade leaves for these calls a v0.1.4 Step recorded.

    For cases no captured store holds: a failed call, a retry, a price. The
    converter is the one the upgrade runs, on the calls it gives it.
    """

    held = HeldContext(
        ContextRecord(
            context_id=ContextId("long-context"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Released",
        )
    )
    turns = []
    for seq, operation in enumerate(operations):
        if operation.request.name != MODEL_INFER_SYSCALL:
            continue
        turn = model_call_turn(
            operation,
            code_run_id=str(getattr(operation.origin, "step_id", "")),
            run_id=str(operation.run_id),
            inference_id=f"{operation.run_id}:admission",
            model_id=None,
            seq=seq,
            turn=seq,
        )
        if turn is not None:
            turns.append(turn)
    held.write(lambda tx: tx.put(*turns))
    return held


class Instance:
    """Several stored Contexts as a read of the whole Instance reaches them."""

    def __init__(self, *stores: ContextStore) -> None:
        self.stores = {store.context_id: store for store in stores}
        self.asked: list[ContextId] = []

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self.stores)

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        self.asked.append(context_id)
        return await self.stores[context_id].read(question)

    async def close(self) -> None:
        for store in self.stores.values():
            await store.log.close()


class WorkedContext(LivedContext):
    """A Context whose model turns state what they cost and how long they took."""

    def __init__(self, store: ContextStore) -> None:
        super().__init__(store)
        # Its opening was the first thing sent to the store.
        self._sent = 1

    async def thinks_and_runs(
        self,
        name: str,
        inference: InferenceAdmission,
        usage: UsageMetrics,
        *,
        turn: int = 0,
        thought: float = 1.5,
        ran: float = 0.0,
        reads_a_file: bool = False,
        during: Callable[[CodeRunClaim], Awaitable[None]] | None = None,
    ) -> CodeRunClaim:
        """The model answers with code after `thought` s; it runs for `ran` s."""

        context_id = self.store.context_id
        answered = self.time + thought
        revision = await self.store.read(goal_revision)
        submission = CodeRunSubmission(
            code_run_id=CodeRunId(name),
            context_id=context_id,
            canonical_code="pass",
            inputs=CodeRuntimePreparation(args=encoded_python_value({})),
            goal_revision=revision,
            inference_origin=inference.origin,
            inference_turn=turn,
        )
        completion = ModelCompletion(
            content="", usage=usage, finish_reason="tool_calls"
        )
        self.time = answered
        await self.happens(
            SUBMIT_CODE_RUN,
            SubmitCodeRun(
                submission=submission,
                provider_completion=completion.model_dump(mode="json"),
                requested_at=OccurredAt(answered - thought),
                message_id=MessageId(f"{name}:submitted"),
                occurred_at=OccurredAt(answered),
                source=SOURCE,
            ),
        )
        claim = CodeRunClaim(
            code_run_id=submission.code_run_id,
            context_id=context_id,
            claim_id=MessageId(f"{name}:claimed"),
            goal_revision=revision,
        )
        await self.happens(
            CLAIM_CODE_RUN,
            ClaimCodeRun(
                claim=claim,
                message_id=claim.claim_id,
                occurred_at=OccurredAt(answered),
                source=SOURCE,
            ),
        )
        if reads_a_file:
            await self.returns(await self.calls(claim, "fs.read", {}))
        if during is not None:
            await during(claim)
        await self.happens(
            SETTLE_CODE_RUN,
            SettleCodeRun(
                settlement=CodeRunSettlement(
                    claim=claim, outcome=CodeRunOutcome.SUCCEEDED
                ),
                awaited=True,
                message_id=MessageId(f"{name}:settled"),
                occurred_at=OccurredAt(answered + ran),
                source=SOURCE,
            ),
        )
        self.time = answered + ran + 10.0
        return claim


async def open_worked_context(
    path: Path,
    *,
    context_id: ContextId = CONTEXT,
    parent: ContextId | None = None,
    layer: AgentRole = AgentRole.PERSONAL,
) -> WorkedContext:
    """A Context just opened, to be told what it did and what that cost."""

    opened = await open_lived_context(
        path, context_id=context_id, parent=parent, layer=layer
    )
    context = WorkedContext(opened.store)
    context.time = opened.time
    return context


async def open_released(scenario: str, directory: Path) -> Instance:
    """The Context stores of one captured v0.1.4 Instance, upgraded to rows."""

    return await open_upgraded(RELEASED / scenario / "instance", directory / scenario)


async def open_upgraded(source: Path, root: Path) -> Instance:
    """A copy at `root` of a stored v0.1.4 Instance, upgraded to rows."""

    shutil.copytree(source, root)
    paths = tuple(sorted((root / "contexts").glob("*/domain.db")))
    owners = [_owner(path) for path in paths]
    report = await run_message_log_generation_upgrades(
        root, (root / "_instance/db/domain.db", *paths)
    )
    assert report.not_upgraded == ()
    stores = []
    for path, owner in zip(paths, owners, strict=True):
        log = await SQLiteMessageLog.open(
            path,
            definitions=context_message_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=LogOwnerId(owner),
            existing_only=True,
        )
        stores.append(ContextStore(log, ContextId(owner)))
    return Instance(*stores)


def released_records(scenario: str, partition: str) -> list[dict[str, object]]:
    """What v0.1.4 itself stored, to state what the upgrade must still add up."""

    found = []
    for path in sorted((RELEASED / scenario / "instance/contexts").glob("*/domain.db")):
        uri = f"{path.as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            found += [
                json.loads(unpack_record_payload(payload))
                for (payload,) in connection.execute(
                    "SELECT payload_json FROM actor_state_record WHERE partition = ?",
                    (partition,),
                )
            ]
    return found


def _owner(path: Path) -> str:
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as connection:
        owner = released_owner(connection)
    assert owner is not None
    return owner.owner_id


__all__ = [
    "DashboardReads",
    "DiagnosticReads",
    "HeldInstance",
    "Instance",
    "WorkedContext",
    "open_released",
    "open_upgraded",
    "open_worked_context",
    "released_records",
    "upgraded_model_calls",
]


class DiagnosticReads(Instance):
    """What the diagnostics ask of the Contexts and of the diagnostic store."""

    def __init__(self, *stores: ContextStore) -> None:
        super().__init__(*stores)
        self.diagnostic_batches = 0

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        measured = StoreBytesView(bytes=0, sampled_at="2026-10-23T00:00:00Z")
        return measured, measured, 1

    async def model_prices(self) -> ModelPrices:
        return ModelPrices()

    async def outside_calls(self) -> tuple[OutsideCalls, ...]:
        return ()

    async def inference_diagnostics(
        self, **_asked: object
    ) -> dict[str, tuple[RuntimeDiagnosticRecord, ...]]:
        self.diagnostic_batches += 1
        return {}


class DashboardReads:
    """What the Dashboard pages ask of stored Contexts, and in `asked` of whom.

    No directory, file or application stands beside them.
    """

    def __init__(self, *stores: ContextStore) -> None:
        self.stores = {store.context_id: store for store in stores}
        self.asked: list[ContextId] = []
        self.messages_read: list[MessageId] = []

    async def read[AnswerT](
        self,
        call: object,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        self.asked.append(context_id)
        return await self.stores[context_id].read(question)

    async def message(
        self, call: object, context_id: ContextId, message_id: MessageId
    ) -> object:
        self.messages_read.append(message_id)
        found = await self.stores[context_id].log.get(message_id)
        if found is None:
            raise LookupError(message_id)
        return found[2]

    async def applications(self, *_asked: object, **_options: object) -> tuple[()]:
        return ()

    async def pending_requests(self, *_asked: object) -> tuple[()]:
        return ()

    async def workspace_folder(self, *_asked: object) -> None:
        return None

    async def stored_title(self, call: object, context_id: ContextId) -> str | None:
        return None

    async def command_receipt(self, *_asked: object) -> None:
        return None

    async def receipt_positions(
        self,
        call: object,
        context_id: ContextId,
        through: LogPosition,
        identities: tuple[MessageId, ...],
    ) -> tuple[int, dict[MessageId, int]]:
        log = self.stores[context_id].log
        found = {identity: await log.get(identity) for identity in identities}
        return 0, {key: int(row[0]) for key, row in found.items() if row}

    async def work_ends(self, *_asked: object) -> tuple[()]:
        return ()


class Workspaces(DashboardReads):
    """Personal and the workspaces it opened, as the directory lists them."""

    def __init__(self, personal: ContextStore, *workspaces: ContextStore) -> None:
        super().__init__(personal, *workspaces)
        self._personal = personal.context_id

    async def directory(self, call: object) -> ContextDirectory:
        personal = self._personal
        return ContextDirectory(
            personal_context_id=personal,
            entries=tuple(
                ContextDirectoryEntry(
                    intent=ContextProvisioningIntent(
                        context_id=owner,
                        parent_context_id=None if owner == personal else personal,
                        layer=AgentRole.PERSONAL
                        if owner == personal
                        else AgentRole.WORKSPACE,
                        operation_id=OperationId(str(owner)),
                        instructions="Recorded work",
                        initial_responsible=responsible_descriptor(owner),
                        initial_declarations=ContextDeclarations(),
                        parent_endpoint=None
                        if owner == personal
                        else responsible_descriptor(personal),
                    ),
                    phase=ContextProvisioningPhase.READY,
                    provisioning_message_id=MessageId(f"provision-{owner}"),
                    opened_message_id=MessageId(f"open-{owner}"),
                )
                for owner in self.stores
            ),
        )


async def open_dated_workspace(
    path: Path, context_id: ContextId, parent: ContextId
) -> WorkedContext:
    """A workspace that worked on four items across three days.

    `Three days` ran one CodeRun at 01:00 of each day, and `Day n only` ran three
    from 02:00 of its day, a minute apart. The model was asked a second after the
    named time and answered 1.5 s later; the code ended 50 s after that time.
    """

    context = await open_worked_context(
        path, context_id=context_id, parent=parent, layer=AgentRole.WORKSPACE
    )
    inference = await context.answers(await context.hears(f"work of {context_id}"))
    runs = [
        (starts, "Three days" if index == 0 else f"Day {day + 1} only")
        for day in range(3)
        for index, starts in enumerate((3600, 7200, 7260, 7320), start=0)
        for starts in (FIRST_DAY + day * DAY_SECONDS + starts,)
    ]
    items = {
        goal: WorkItemId(f"{context_id}-{goal}")
        for goal in ("Three days", "Day 1 only", "Day 2 only", "Day 3 only")
    }
    await context.store.step(
        lambda tx: tx.put(
            *(
                WorkItemRecord(
                    context_id=context_id,
                    work_item_id=identity,
                    goal=goal,
                    phase=WorkPhase.COMPLETED,
                    clock=WorkClock(
                        created_at=OccurredAt(FIRST_DAY),
                        updated_at=OccurredAt(FIRST_DAY + 3 * DAY_SECONDS),
                        terminal_at=OccurredAt(FIRST_DAY + 3 * DAY_SECONDS),
                    ),
                )
                for goal, identity in items.items()
            )
        )
    )
    served = {}
    for turn, (starts, goal) in enumerate(runs):
        name = f"{context_id}-code-{turn}"
        context.time = starts + 1.0
        await context.thinks_and_runs(
            name,
            inference,
            UsageMetrics(
                input_tokens=1_000 + turn,
                output_tokens=40,
                total_cost=(1_040 + turn) / 1_000_000,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
            turn=turn,
            ran=47.5,
        )
        served[name] = (items[goal],)

    def names(tx: ContextTransaction) -> None:
        for record in tx.all(CODE_RUN_RECORD):
            work = served[str(record.code_run_id)]
            tx.put(record.model_copy(update={"work_item_ids": work}))
        for turn in tx.all(TURN):
            work = served[str(turn.code_run_id)]
            tx.put(turn.model_copy(update={"work_item_ids": work}))

    await context.store.step(names)
    return context


class ActivityReads(Workspaces):
    """What the activity feed asks of stored Contexts and their logs."""

    async def message(
        self, call: object, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.stores[context_id].log.get(message_id)

    async def named_time_page(
        self,
        call: object,
        context_id: ContextId,
        *,
        name: MessageName,
        high_water: LogPosition,
        before: tuple[OccurredAt, LogPosition] | None,
        not_before: OccurredAt | None,
        limit: int,
    ) -> MessageLogPage:
        return await self.stores[context_id].log.read_named_before_time(
            name,
            high_water=high_water,
            before=None
            if before is None
            else MessageTimeKey(occurred_at=before[0], sequence=before[1]),
            limit=limit,
            not_before=not_before,
        )
