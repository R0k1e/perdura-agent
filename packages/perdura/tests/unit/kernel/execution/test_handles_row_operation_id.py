"""What one [Handles] row states, read as the pairs of its comment.

WAIT-VIEW-009: a row shows the id its later handle.ready carries.
HRO-ROW-STATES-THE-OPERATION, HRO-RUNNING-ROW-SAYS-HOW-FAR,
HRO-SETTLED-ROW-SAYS-HOW-IT-ENDED and HRO-A-FINISHED-ROW-IS-SHORT: a row states the
Operation its Handle names, and a finished Handle's row states one fact. The
pairs are the contract; how a row spells them is the renderer's.
"""

from __future__ import annotations

import re

import pytest
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneHandleOperation,
)
from perdura.abi.tool.handle_status import (
    ReferenceState,
    ResultState,
    SessionState,
)
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    render_handles_section,
)
from pydantic import JsonValue

_PAIR = re.compile(r'(?P<key>\w+)=(?P<value>"(?:[^"\\]|\\.)*"|\S+)')
_PROJECTION = {"query": "tides"}


def _row(
    identity: dict[str, JsonValue],
    *,
    reference: ReferenceState = ReferenceState.PRESENT,
    session: SessionState | None = None,
    result: ResultState | None = ResultState.PENDING,
    details: dict[str, JsonValue] | None = None,
    operation: AgentDataPlaneHandleOperation | None = None,
    lifecycle_kind: HandleLifecycleKind = HandleLifecycleKind.DURABLE_CONTROL,
    handle_type: str = "ShellInvocationHandle",
) -> AgentDataPlaneHandleObservation:
    return AgentDataPlaneHandleObservation(
        public_path="handle",
        handle_type=handle_type,
        lifecycle_kind=lifecycle_kind,
        state=HandleStateResult(
            kind=handle_type,
            identity=identity,
            reference=reference,
            session=session,
            result=result,
            summary="",
            details=details or {},
        ),
        operation=operation,
    )


def _stated(observation: AgentDataPlaneHandleObservation) -> dict[str, str]:
    """The comment of the one row *observation* renders, as its raw pairs."""

    rendered = render_handles_section((observation,))
    declaration, _, comment = rendered.partition("  # ")
    assert declaration == f"{observation.public_path}: {observation.handle_type}"
    return {match["key"]: match["value"] for match in _PAIR.finditer(comment)}


def test_elapsed_seconds_alone_do_not_change_a_running_row() -> None:
    handle = _row(
        {"operation_id": "op-7"},
        operation=AgentDataPlaneHandleOperation(elapsed_seconds=2, read=False),
    )
    later = handle.model_copy(
        update={
            "operation": AgentDataPlaneHandleOperation(elapsed_seconds=40, read=False)
        }
    )
    assert render_handles_section((handle,)) == render_handles_section((later,))


def test_a_handle_keeps_its_state_fields_when_the_result_is_read() -> None:
    running = _stated(
        _row(
            {"operation_id": "op-7"},
            details=_PROJECTION,
            operation=AgentDataPlaneHandleOperation(
                outcome=None, elapsed_seconds=2, deadline_seconds=30, read=False
            ),
        )
    )
    settled = _stated(
        _row(
            {"operation_id": "op-7"},
            details=_PROJECTION,
            operation=AgentDataPlaneHandleOperation(
                outcome=OperationOutcome.SUCCEEDED,
                elapsed_seconds=3,
                deadline_seconds=30,
                read=True,
            ),
        )
    )
    unread = _stated(
        _row(
            {"operation_id": "op-7"},
            details=_PROJECTION,
            operation=AgentDataPlaneHandleOperation(
                outcome=OperationOutcome.SUCCEEDED,
                elapsed_seconds=3,
                deadline_seconds=30,
                read=False,
            ),
        )
    )
    assert running.keys() == settled.keys()
    assert running["status"] == "running"
    assert settled["status"] == OperationOutcome.SUCCEEDED.value
    assert unread["result"] == "unread"
    assert "elapsed" not in settled and "read" not in settled
    assert settled["query"] == running["query"]


def test_an_agent_row_states_pause_only_while_paused() -> None:
    active = _stated(_row({}, details={"goal": "Collect", "paused": False}))
    paused = _stated(_row({}, details={"goal": "Collect", "paused": True}))
    assert active.keys() == paused.keys() - {"paused"}
    assert paused["paused"] == "True"


@pytest.mark.parametrize("phase", ["completed", "cancelled"])
def test_a_finished_work_item_keeps_its_callable_name_and_phase(phase: str) -> None:
    detail = {"goal": "Ship the result", "done_when": ["Acceptance passed"]}
    active = _row(
        {}, handle_type="WorkItemHandle", details={"phase": "active", **detail}
    )
    finished = _row(
        {}, handle_type="WorkItemHandle", details={"phase": phase, **detail}
    )
    assert _stated(active)["goal"] == '"Ship the result"'
    assert _stated(finished) == {"phase": phase}
    assert finished.state.details["done_when"] == ["Acceptance passed"]
