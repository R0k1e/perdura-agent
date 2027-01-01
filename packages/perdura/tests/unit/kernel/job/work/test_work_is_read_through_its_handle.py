"""Work reaches the Agent through its Handle, and the Dashboard through its own record.

There is no resident Work prompt section. This module holds the public
traversal that follows from it: a Dashboard record written under the removed
Agent-facing item type still decodes.
"""

from __future__ import annotations

from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
    DashboardWorkItem,
    DashboardWorkItemAssembly,
)
from perdura.primitive.identities import WorkItemId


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
