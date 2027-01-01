"""One WorkItem as the Dashboard states it, from the rows of its Context."""

from __future__ import annotations

from perdura.app.channel_views import sender_identity
from perdura.app.code_run_facts import code_run_figures, require_code_run
from perdura.app.code_run_views import code_run_view
from perdura.contracts.dashboard.code_runs import DashboardWorkTransitionKind
from perdura.contracts.dashboard.contexts import (
    DashboardContextEvidenceRefView,
    DashboardContextWorkItemView,
    DashboardContextWorkPhase,
)
from perdura.contracts.dashboard.inferences import DashboardCodeRunRef
from perdura.contracts.dashboard.work_items import (
    DashboardContextWorkItemDetailView,
    DashboardWorkItemRefView,
)
from perdura.kernel.communication.channel_rows import endpoint_row
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    MESSAGE,
    RESULT_PUBLICATION,
    WORK_ITEM,
)
from perdura.kernel.context.work.end_rows import current_end
from perdura.kernel.context.work.records import WorkItemRecord, WorkRef
from perdura.kernel.execution.agent_projection import message_preview
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import InferenceAddress, WorkItemId
from perdura.primitive.text import clip_cell


def work_item_view(
    rows: ContextRows, item: WorkItemRecord
) -> DashboardContextWorkItemView:
    completions = tuple(
        stored.publication
        for stored in rows.where(
            RESULT_PUBLICATION, "work_item", str(item.work_item_id)
        )
    )
    if completions:
        version = max((ref.version for ref in completions[-1].refs), default=None)
    else:
        version = item.results[-1].version if item.results else None
    return DashboardContextWorkItemView(
        context_id=rows.context.context_id,
        work_item_id=item.work_item_id,
        goal=item.goal,
        done_when=item.done_when,
        phase=DashboardContextWorkPhase(item.phase.value),
        result_ids=(
            *(head.message_id for head in item.results),
            *dict.fromkeys(
                ref.version_id for completion in completions for ref in completion.refs
            ),
        ),
        result_version=version,
        refs=tuple(
            DashboardContextEvidenceRefView(
                message_id=ref.message_id, channel_id=ref.channel_id
            )
            for ref in item.refs
        ),
    )


def work_item_detail(
    rows: ContextRows, *, work_item_id: WorkItemId
) -> DashboardContextWorkItemDetailView:
    item = rows.get(WORK_ITEM, str(work_item_id))
    if item is None:
        raise LookupError(f"WorkItem does not exist: {work_item_id}")
    ended = current_end(rows, item)
    code_runs = tuple(
        code_run_view(rows, require_code_run(rows, str(run.code_run_id)))
        for run in code_run_figures(rows, work_item_id)
    )
    return DashboardContextWorkItemDetailView(
        **work_item_view(rows, item).model_dump(mode="python"),
        origin=item.origin.value,
        created_by_inference_id=None
        if item.created_by_run_id is None
        else InferenceAddress(str(item.created_by_run_id)),
        created_from=next(
            (
                DashboardCodeRunRef(
                    context_id=view.context_id,
                    inference_id=view.inference_id,
                    code_run_id=view.code_run_id,
                )
                for view in code_runs
                if view.code_run_id == item.created_from_step_id
                or any(
                    change.work_item_id == work_item_id
                    and change.transition is DashboardWorkTransitionKind.CREATED
                    for change in view.work_item_transitions
                )
            ),
            None,
        ),
        cancellation_outcome=None
        if ended is None or ended.cancellation is None
        else ended.cancellation.value,
        evidence=tuple(_evidence(rows, ref) for ref in item.refs),
        code_runs=code_runs,
    )


def _evidence(rows: RowReader, ref: WorkRef) -> DashboardWorkItemRefView:
    posted = rows.get(MESSAGE, str(ref.message_id))
    if (
        posted is not None
        and ref.channel_id is not None
        and ref.channel_id != posted.channel_id
    ):
        raise ValueError("WorkItem evidence names another Message Channel")
    return DashboardWorkItemRefView(
        ref=clip_cell(str(ref.message_id), 256),
        message_id=ref.message_id,
        channel_id=ref.channel_id if posted is None else posted.channel_id,
        sender=None
        if posted is None
        else sender_identity(
            endpoint_row(rows, posted.sender_endpoint_id).endpoint
        ).display_name,
        preview=None if posted is None else message_preview(rows, posted),
    )


__all__ = ["work_item_detail", "work_item_view"]
