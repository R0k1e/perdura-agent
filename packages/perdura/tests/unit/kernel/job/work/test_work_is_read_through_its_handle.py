"""Work reaches the Agent through its Handle, and the Dashboard through its own record.

There is no resident Work prompt section. This module holds the public
traversals proving what follows from it: the Agent-facing
Data Plane carries no Work projection at all, while the Dashboard's per-Step
historical record is built straight from committed ``WorkState`` and keeps
every value it had.
"""

from __future__ import annotations

from helpers.long_context_history import long_context
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.notice.agent_context import (
    AgentDataPlane,
    AgentDataPlaneFilesystem,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.projection import project_work_item_handle_data
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkPhase,
    WorkRef,
    WorkState,
    WorkWaitRegistration,
)
from perdura.kernel.context.work.wait import DeadlineWorkWait
from perdura.kernel.execution.agent_projection import (
    build_agent_data_plane,
    build_dashboard_work_items,
)
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
    DashboardWorkItem,
    DashboardWorkItemAssembly,
)
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    WorkItemId,
)

_CONTEXT = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
_CONTEXT_ID = _CONTEXT.record.context_id
_RUN_ID = _CONTEXT.runs[0].invocation.run_id
_USER_TIMEZONE = "UTC"
_DEADLINE = OccurredAt(1_780_000_000.0)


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
                active_wait=WorkWaitRegistration(
                    run_id=_RUN_ID,
                    registration_id=MessageId("wait-1"),
                    registration_position=LogPosition(7),
                    wait=DeadlineWorkWait(due_at=_DEADLINE),
                ),
            ),
        ),
    )


def _context_state(work: WorkState) -> ContextState:
    return _CONTEXT.model_copy(update={"work": work})


def _plane(state: ContextState) -> AgentDataPlane:
    return build_agent_data_plane(
        reference_inputs=(),
        state=state,
        skills=(),
        contributions=(),
        filesystem=AgentDataPlaneFilesystem(),
        run=state.runs[0],
        settings=ExecutionSettings(user_timezone=_USER_TIMEZONE),
    )


def test_the_dashboard_work_record_is_built_from_committed_work_state() -> None:
    """WORK-HANDLE-ONLY-002: the record's exact content, built the new way."""

    record = build_dashboard_work_items(_work_state(), user_timezone=_USER_TIMEZONE)

    assert record == (
        DashboardWorkItemAssembly(
            work_item_id=WorkItemId("work:research"),
            item=DashboardWorkItem(
                goal="Research the topic",
                done_when=(),
                phase="completed",
                active_wait=None,
            ),
        ),
        DashboardWorkItemAssembly(
            work_item_id=WorkItemId("work:draft"),
            item=DashboardWorkItem(
                goal="Draft the report",
                done_when=(),
                phase="active",
                # The prerequisite is COMPLETED and is still named: this
                # record states what the item depended on at that Step, not
                # what still blocks it.
                active_wait=(
                    "deadline due_at="
                    + render_iso_timestamp(
                        float(_DEADLINE), timezone_name=_USER_TIMEZONE
                    )
                ),
            ),
        ),
    )


def test_the_wait_rendering_has_one_implementation() -> None:
    """WORK-HANDLE-ONLY-003: both callers of the renderer agree exactly."""

    work = _work_state()
    record = build_dashboard_work_items(work, user_timezone=_USER_TIMEZONE)
    draft = next(
        assembly
        for assembly in record
        if assembly.work_item_id == WorkItemId("work:draft")
    )
    payload = project_work_item_handle_data(
        work,
        WorkItemId("work:draft"),
        user_timezone=_USER_TIMEZONE,
        ref_locations={},
    )

    assert draft.item.active_wait == payload["active_wait_display"]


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


def test_the_agent_data_plane_no_longer_carries_work() -> None:
    """Work affects the Dashboard record independently of the Agent plane."""

    work = _work_state()
    with_work = _context_state(work)
    without_work = _context_state(WorkState())

    assert _plane(with_work) == _plane(without_work)

    record_with_work = build_dashboard_work_items(
        with_work.work, user_timezone=_USER_TIMEZONE
    )
    record_without_work = build_dashboard_work_items(
        without_work.work, user_timezone=_USER_TIMEZONE
    )

    assert len(record_with_work) == len(work.items) == 2
    assert record_without_work == ()
    assert record_with_work != record_without_work


def test_the_dashboard_record_survives_a_later_goal_revision() -> None:
    """WORK-HANDLE-ONLY-002: capture at assembly time, not a live lookup.

    A goal is not unique and is revisable, so the historical record must be
    the one built when the Step ran. Revising the live goal to collide with a
    sibling's leaves the already-built record untouched, while a record built
    from the revised state differs -- the property a goal-keyed live lookup
    would lose.
    """

    original = build_dashboard_work_items(_work_state(), user_timezone=_USER_TIMEZONE)
    revised_state = _work_state()
    revised = WorkState(
        items=tuple(
            item.model_copy(update={"goal": "Research the topic"})
            for item in revised_state.items
        ),
    )
    later = build_dashboard_work_items(revised, user_timezone=_USER_TIMEZONE)

    assert tuple(assembly.item.goal for assembly in original) == (
        "Research the topic",
        "Draft the report",
    )
    assert tuple(assembly.item.goal for assembly in later) == (
        "Research the topic",
        "Research the topic",
    )
    assert tuple(assembly.work_item_id for assembly in later) == tuple(
        assembly.work_item_id for assembly in original
    )
