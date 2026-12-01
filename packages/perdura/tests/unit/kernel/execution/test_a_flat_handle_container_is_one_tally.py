"""A flat container of Handles is stated once, as a count per status.

HRO-FLAT-CONTAINER-IS-ONE-TALLY: the elements of a
list, tuple or dict whose every element is a Handle have no row of their own;
the container states how many of them run and how each of the others ended,
and it is restated when a count moved, not when a running element's elapsed
time did.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneHandleOperation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSectionKind,
)
from perdura.abi.tool.handle_status import ReferenceState, ResultState
from perdura.abi.tool.specification import HandleLifecycleKind, HandleStateResult
from perdura.kernel.execution.agent_prompt_namespace_rendering import (
    HandleContainerTally,
    handle_container_tallies,
    render_handles_section,
)
from perdura.kernel.execution.agent_prompt_segments import (
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.agent_prompt_state_form import build_current_state
from perdura.primitive.identities import StepSeq

_FLAT = frozenset({"searches"})


def _element(
    index: int, outcome: OperationOutcome | None, *, elapsed: int
) -> AgentDataPlaneHandleObservation:
    return AgentDataPlaneHandleObservation(
        public_path=f"searches[{index}]",
        handle_type="WebSearchHandle",
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        state=HandleStateResult(
            kind="web_search",
            identity={"operation_id": f"handle:web:job:{index}"},
            reference=ReferenceState.PRESENT,
            result=ResultState.PENDING if outcome is None else ResultState.COMPLETED,
            summary="",
            details={"query": f"query {index}"},
        ),
        operation=AgentDataPlaneHandleOperation(
            outcome=outcome, elapsed_seconds=elapsed, deadline_seconds=30, read=False
        ),
    )


def _namespace(
    *handles: AgentDataPlaneHandleObservation,
    flat: frozenset[str] = _FLAT,
) -> AgentDataPlaneNamespaceObservation:
    return AgentDataPlaneNamespaceObservation(
        functions=(),
        handles=handles,
        variables=(),
        variable_memory_total_bytes=0,
        flat_handle_container_public_paths=flat,
    )


def _row_names(body: str) -> list[str]:
    """The name each rendered row leads with, which is all a row is read for."""

    return [row.split("  # ")[0].split(":")[0] for row in body.splitlines()]


def _changes_handle_rows(
    previous: AgentDataPlaneNamespaceObservation,
    current: AgentDataPlaneNamespaceObservation,
) -> list[str]:
    state = build_current_state(
        step_index=StepSeq(2),
        sections=(),
        namespace=current,
        anchor_found=True,
        previous=RetainedStateSegment(
            form=StateSegmentForm.FULL, namespace_observation=previous
        ),
        full_required=None,
    )
    assert state.form is StateSegmentForm.CHANGES
    return [
        name
        for section in state.sections
        if section.kind == AgentDataPlaneSectionKind.HANDLES
        for name in _row_names(section.body)
    ]


def test_a_tally_counts_the_elements_of_a_flat_container_per_status() -> None:
    handles = (
        _element(0, None, elapsed=3),
        _element(1, None, elapsed=3),
        _element(2, OperationOutcome.SUCCEEDED, elapsed=2),
        _element(3, OperationOutcome.SUCCEEDED, elapsed=1),
        _element(4, OperationOutcome.FAILED, elapsed=1),
    )

    assert handle_container_tallies(handles, _FLAT) == (
        HandleContainerTally(
            public_path="searches",
            elements=5,
            counts=(
                ("running", 2),
                (OperationOutcome.SUCCEEDED.value, 2),
                (OperationOutcome.FAILED.value, 1),
            ),
        ),
    )


def test_a_flat_container_is_one_row_and_its_elements_have_none() -> None:
    handles = (
        _element(0, None, elapsed=3),
        _element(1, OperationOutcome.SUCCEEDED, elapsed=2),
    )

    body = render_handles_section(
        handles,
        flat_handle_container_public_paths=_FLAT,
        container_tallies=handle_container_tallies(handles, _FLAT),
    )

    assert _row_names(body) == ["searches"]


def test_a_container_with_an_element_that_is_no_handle_is_not_tallied() -> None:
    handles = (_element(0, None, elapsed=3),)
    mixed: frozenset[str] = frozenset()

    assert handle_container_tallies(handles, mixed) == ()
    body = render_handles_section(handles, flat_handle_container_public_paths=mixed)
    assert _row_names(body) == ["searches[0]"]


def test_a_moved_elapsed_time_does_not_restate_a_flat_container() -> None:
    previous = _namespace(_element(0, None, elapsed=3), _element(1, None, elapsed=3))
    current = _namespace(_element(0, None, elapsed=9), _element(1, None, elapsed=9))

    assert _changes_handle_rows(previous, current) == []


def test_a_settled_element_restates_its_container_once() -> None:
    previous = _namespace(_element(0, None, elapsed=3), _element(1, None, elapsed=3))
    current = _namespace(
        _element(0, OperationOutcome.SUCCEEDED, elapsed=5),
        _element(1, None, elapsed=9),
    )

    assert _changes_handle_rows(previous, current) == ["searches"]
