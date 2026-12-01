"""An interrupted Step's next prompt states the namespace that actually remains.

A temporary Host renders the prompt. A sandbox that kills itself is a process
replacement. An ordinary exception leaves the residency resident. A first Step
of a never-interrupted Context carries no recovery notice.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from helpers.queued_inference import execute_python_turn
from helpers.recorded_run import RecordedRun, run_and_record
from perdura.abi.notice.agent_context import (
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
)
from perdura.contracts.dashboard.steps import (
    DashboardStateSegmentForm,
    DashboardStepFullContextView,
)
from perdura.kernel.execution.models import StepError
from perdura.kernel.execution.sandbox_errors import is_dead_residency_error
from perdura.kernel.run.projections import StepProjection

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.namespace")

_KILL = execute_python_turn(
    "Ending this process.",
    "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)",
)
_BIND_AND_RAISE = execute_python_turn(
    "Binding a name, then raising an ordinary exception.",
    'marker = "kept"\nraise RuntimeError("ordinary")',
)
_RETURN = execute_python_turn("Returning after the Step.", 'return "done"')


def _recovery(step: DashboardStepFullContextView) -> AgentDataPlaneSection | None:
    found = tuple(
        section
        for section in step.data_plane_sections or ()
        if section.kind is AgentDataPlaneSectionKind.NAMESPACE_RECOVERY
    )
    assert len(found) <= 1
    return found[0] if found else None


def _variable_section(step: DashboardStepFullContextView) -> str:
    sections = tuple(
        section.body
        for section in step.data_plane_sections or ()
        if section.kind is AgentDataPlaneSectionKind.VARIABLES
    )
    assert len(sections) == 1
    return sections[0]


def _names(step: DashboardStepFullContextView) -> frozenset[str]:
    return frozenset(item.public_path for item in step.live_variables or ())


def _error(step: StepProjection) -> StepError:
    assert step.terminal is not None
    assert step.terminal.error is not None
    return step.terminal.error


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program binds one name, raises, then signals its own process; it installs nothing.",
)
@pytest.mark.anyio
async def test_a_replaced_later_step_names_the_restored_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_BIND_AND_RAISE, _KILL, _RETURN),
        task="keep a name across an ordinary exception, then replace the process",
    )
    raised, killed, resumed = _contexts(run)

    assert _recovery(raised) is None
    ordinary = _error(run.steps()[0])
    assert is_dead_residency_error(ordinary) is False
    assert "marker" in _names(killed)
    assert "marker" in _variable_section(killed)
    assert _recovery(killed) is None
    death = _error(run.steps()[1])
    assert is_dead_residency_error(death) is True
    restored = _recovery(resumed)
    assert restored is not None
    head = run.state.steps[0]
    assert head.terminal is not None
    assert head.terminal.namespace_manifest_sha256 is not None
    assert f"Step {int(head.seq)}" in restored.body
    assert resumed.state_form is DashboardStateSegmentForm.FULL
    assert "marker" in _names(resumed)
    assert "marker" in _variable_section(resumed)
    assert all(
        line and line not in death.agent_sentence for line in restored.body.splitlines()
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The program signals its own process before any name is bound; it installs nothing.",
)
@pytest.mark.anyio
async def test_a_replaced_first_step_states_that_no_user_namespace_was_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await run_and_record(
        tmp_path / "instance",
        monkeypatch,
        (_KILL, _RETURN),
        task="replace the process before any namespace is saved",
    )
    fresh, resumed = _contexts(run)

    assert _recovery(fresh) is None
    interrupted = run.state.steps[0]
    assert interrupted.terminal is not None
    assert interrupted.terminal.namespace_manifest_sha256 is None
    restored = _recovery(resumed)
    assert restored is not None
    assert re.search(r"Step \d+", restored.body) is None
    assert "marker" not in _names(resumed)
    assert resumed.state_form is DashboardStateSegmentForm.FULL
    completed = run.state.namespace_head
    assert completed is not None
    assert completed.step_id == run.state.steps[1].step_id
    death = _error(run.steps()[0])
    assert is_dead_residency_error(death) is True
    assert all(
        line and line not in death.agent_sentence for line in restored.body.splitlines()
    )


def _contexts(run: RecordedRun) -> tuple[DashboardStepFullContextView, ...]:
    by_id = {item.step_id: item for item in run.step_contexts}
    return tuple(by_id[step.step_id] for step in run.steps())
