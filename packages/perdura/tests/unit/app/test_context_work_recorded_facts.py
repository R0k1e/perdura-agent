"""Context Work review preserves the evidence its CodeRuns actually recorded."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.dashboard_queries import dashboard_queries
from helpers.histories_on_rows import (
    DashboardReads,
    WorkedContext,
    open_worked_context,
)
from helpers.long_context_reads import call_context
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.contracts.dashboard.code_runs import DashboardCodeRunView
from perdura.kernel.context.code_run_state import CodeRunClaim, InferenceAdmission
from perdura.kernel.context.rows import ENDPOINT, MESSAGE
from perdura.kernel.context.work.models import WorkItemRecord, WorkPhase, WorkRef
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)

pytestmark = pytest.mark.anyio

WORK_ID = WorkItemId("work:review")
OTHER_WORK_ID = WorkItemId("work:second")
UNRESOLVED_ID = MessageId("unresolved:" + "x" * 400)
BRIEF = MessageId("Ship the report")
FOLLOW_UP = MessageId("And review it")


@dataclass
class Review:
    context: WorkedContext

    @property
    def context_id(self) -> ContextId:
        return self.context.store.context_id

    def queries(self) -> ContextDashboardQueries:
        return dashboard_queries(
            DashboardReads(self.context.store), clock=lambda: OccurredAt(10_000)
        )

    async def detail(self, work_item_id: WorkItemId = WORK_ID):
        return await self.queries().work_item(
            call_context(), self.context_id, work_item_id
        )

    async def cites(self, *refs: WorkRef) -> None:
        """State the two WorkItems, the first citing these Messages."""

        await self.context.store.step(
            lambda tx: tx.put(
                WorkItemRecord(
                    work_item_id=WORK_ID,
                    context_id=self.context_id,
                    goal="Ship the revised report",
                    phase=WorkPhase.ACTIVE,
                    refs=refs,
                ),
                WorkItemRecord(
                    work_item_id=OTHER_WORK_ID,
                    context_id=self.context_id,
                    goal="Review the report",
                ),
            )
        )


async def _code(
    context: WorkedContext,
    name: str,
    inference: InferenceAdmission,
    turn: int,
    *calls: tuple[str, WorkItemId],
    failed: tuple[str, WorkItemId] | None = None,
    pending: tuple[str, WorkItemId] | None = None,
) -> CodeRunClaim:
    async def work(claim: CodeRunClaim) -> None:
        for tool, item in calls:
            call = await context.calls(claim, tool, {"work_item_id": str(item)})
            await context.returns(call, {"work_item_id": str(item)})
        if failed is not None:
            call = await context.calls(claim, failed[0], {"work_item_id": failed[1]})
            await context.breaks(call)
        if pending is not None:
            await context.calls(
                claim,
                pending[0],
                {"work_item_id": pending[1]},
                phase=OperationPhase.REQUEST_COMMITTED,
            )

    return await context.thinks_and_runs(
        name, inference, UsageMetrics(), turn=turn, during=work
    )


@pytest.fixture
async def review(tmp_path: Path) -> AsyncIterator[Review]:
    context = await open_worked_context(tmp_path / "work.db")
    await context.hears(str(BRIEF))
    built = Review(context)
    # A settling CodeRun keeps only the WorkItems that exist.
    await built.cites(WorkRef(message_id=BRIEF), WorkRef(message_id=UNRESOLVED_ID))
    first = await context.answers(BRIEF, inference_id="run-0")
    await _code(
        context,
        "z-creator",
        first,
        0,
        ("work.create", WORK_ID),
        ("work.start", WORK_ID),
    )
    await _code(context, "bystander", first, 1)
    await context.concludes(first, turn=2)
    await context.hears(str(FOLLOW_UP))
    second = await context.answers(FOLLOW_UP, inference_id="run-1")
    await _code(
        context,
        "a-reviser",
        second,
        0,
        ("work.update", WORK_ID),
        ("work.create", OTHER_WORK_ID),
    )
    await _code(
        context,
        "passive-reader",
        second,
        1,
        failed=("work.update", WORK_ID),
        pending=("work.update", WORK_ID),
    )
    endpoint_id = str(dashboard_endpoint_id(context.store.context_id))
    endpoint = await context.store.read(lambda rows: rows.get(ENDPOINT, endpoint_id))
    assert endpoint is not None
    named = endpoint.endpoint.descriptor.model_copy(update={"name": "Ada"})
    await context.store.step(
        lambda tx: tx.put(
            endpoint.model_copy(
                update={
                    "endpoint": endpoint.endpoint.model_copy(
                        update={"descriptor": named}
                    )
                }
            )
        )
    )
    yield built
    await context.close()


def _changes(code_run: DashboardCodeRunView, work_item_id: WorkItemId) -> list[str]:
    return [
        change.transition.value
        for change in code_run.work_item_transitions
        if change.work_item_id == work_item_id
    ]


async def test_work_detail_orders_actual_activity_across_runs_and_items(
    review: Review,
) -> None:
    work = await review.detail()
    second = await review.detail(OTHER_WORK_ID)

    assert [
        (
            code_run.inference_id,
            code_run.code_run_id,
            code_run.number,
            _changes(code_run, WORK_ID),
        )
        for code_run in work.code_runs
    ] == [
        ("run-0", "z-creator", 0, ["created", "started"]),
        ("run-1", "a-reviser", 2, ["revised"]),
    ]
    assert [
        (code_run.code_run_id, _changes(code_run, OTHER_WORK_ID))
        for code_run in second.code_runs
    ] == [("a-reviser", ["created"])]
    assert await review.detail() == work


async def test_work_detail_resolves_evidence_and_bounds_only_unresolved_display(
    review: Review,
) -> None:
    posted = await review.context.store.read(lambda rows: rows.get(MESSAGE, str(BRIEF)))
    assert posted is not None

    resolved, unresolved = (await review.detail()).evidence

    assert resolved.message_id == BRIEF
    assert resolved.sender == "Ada"
    assert resolved.preview == str(BRIEF)
    assert resolved.channel_id == posted.channel_id
    assert unresolved.message_id == UNRESOLVED_ID
    assert unresolved.preview is None
    assert unresolved.sender is None
    assert len(unresolved.ref) <= 256
    assert unresolved.ref.startswith("unresolved:")


async def test_work_detail_refuses_a_ref_that_names_another_channel(
    review: Review,
) -> None:
    await review.cites(
        WorkRef(message_id=BRIEF, channel_id=ChannelId("another-channel"))
    )

    with pytest.raises(ValueError, match="another Message Channel"):
        await review.detail()


async def test_failed_and_unsettled_operations_do_not_claim_activity(
    review: Review,
) -> None:
    detail = await review.detail()

    assert [code_run.code_run_id for code_run in detail.code_runs] == [
        "z-creator",
        "a-reviser",
    ]


async def test_work_evidence_keeps_creation_citations_in_recorded_order(
    review: Review,
) -> None:
    refs = (WorkRef(message_id=FOLLOW_UP), WorkRef(message_id=BRIEF))
    await review.cites(*refs)

    detail = await review.detail()

    expected = [ref.message_id for ref in refs]
    assert [ref.message_id for ref in detail.refs] == expected
    assert [ref.message_id for ref in detail.evidence] == expected
