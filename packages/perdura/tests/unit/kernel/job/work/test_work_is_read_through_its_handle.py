"""Work reaches the Agent through its Handle, and the Dashboard through its own record.

There is no resident Work prompt section. This module holds the public
traversals proving what follows from it: the Agent-facing
Data Plane carries no Work projection at all, while the Dashboard's per-Step
historical record is built straight from committed ``WorkState`` and keeps
every value it had.
"""

from __future__ import annotations

from helpers.long_context_history import long_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkState,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
    DashboardWorkItem,
    DashboardWorkItemAssembly,
)
from perdura.primitive.identities import (
    MessageId,
    WorkItemId,
)

_CONTEXT = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
_CONTEXT_ID = _CONTEXT.record.context_id
_RUN_ID = _CONTEXT.runs[0].invocation.run_id
_USER_TIMEZONE = "UTC"


def _work_state() -> WorkState:
    """Two items whose relation distinguishes every field the record carries.

    ``research`` is COMPLETED and is ``draft``'s prerequisite, so a record
    that named only *unmet* prerequisites would drop it -- which is exactly
    the difference between this record and the Handle payload's
    ``unmet_prerequisite_goals``.
    """

    return WorkState(
        items=(
            WorkItemRecord(
                work_item_id=WorkItemId("work:research"),
                context_id=_CONTEXT_ID,
                goal="Research the topic",
                phase=WorkPhase.COMPLETED,
            ),
            WorkItemRecord(
                work_item_id=WorkItemId("work:draft"),
                context_id=_CONTEXT_ID,
                goal="Draft the report",
                phase=WorkPhase.ACTIVE,
                refs=(
                    WorkRef(message_id=MessageId("m-1")),
                    WorkRef(message_id=MessageId("m-2")),
                    WorkRef(message_id=MessageId("m-3")),
                ),
            ),
        ),
    )


def _context_state(work: WorkState) -> ContextState:
    return _CONTEXT.model_copy(update={"work": work})


def test_a_recorded_work_item_assembly_decodes_into_the_dashboard_item() -> None:
    """WORK-HANDLE-ONLY-002: an already-recorded snapshot decodes unchanged.

    ``dashboard_assembly`` rides inside the committed ``model.infer``
    request, so the payload written under the removed Agent-facing item type
    must still decode. It does because the Dashboard-side type declares the
    same field set under the same ``item`` key.
    """

    recorded = {
        "work_items": [
            {
                "work_item_id": "work:draft",
                "item": {
                    "goal": "Draft the report",
                    "done_when": "",
                    "phase": "ready",
                    "active_wait": None,
                },
            }
        ],
        "skills": [],
        "instruction_files": [],
        "code_history": {},
    }

    decoded = DashboardAssemblyFacts.model_validate(recorded)

    assert decoded.work_items == (
        DashboardWorkItemAssembly(
            work_item_id=WorkItemId("work:draft"),
            item=DashboardWorkItem(
                goal="Draft the report",
                done_when=(),
                phase="ready",
                active_wait=None,
            ),
        ),
    )
