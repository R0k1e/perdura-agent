"""The CodeRuns an inference makes before a scenario's WorkItem is admitted.

A scenario whose subject is something else -- a check run, a trace
identity, a CodeRun settlement -- still opens a WorkItem when the scenario
needs one, so the CodeRuns that do it live here once rather than being
retyped, slightly differently, in every scenario. A workspace write does
not require one. `work.create` takes the refs the caller passes; this
prelude cites the Context's opening Message, which the scripted server reads
from the Provider input.

`OBSERVE_INPUT_PROGRAM` writes into the Context private directory and reads it
through `show`.

`GROUNDED_WORK_PRELUDE` adds the commit CodeRun for scenarios that open a
WorkItem; add `GROUNDED_WORK_PRELUDE_STEPS` to any CodeRun number such a test
asserts on, and insert `CLOSE_GROUNDED_WORK_PROGRAM` before the CodeRun that
reports, since the work a scenario opened is its own to close.
"""

from __future__ import annotations

from helpers.queued_inference import ExecutePythonTurn, execute_python_turn
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

OBSERVE_INPUT_PROGRAM = execute_python_turn(
    "Observing one input before committing to anything.",
    """from pathlib import Path

prelude_input = Path(me.agentdir) / "prelude-input.txt"
prelude_input.write_text("one observed input\\n", encoding="utf-8")
await show(path=str(prelude_input))""",
)

_COMMIT_PROGRAM = execute_python_turn(
    "Committing to the work this scenario performs.",
    """scenario_work = await work.create(
    goal="Perform this scenario's own workspace effects.",
    refs=[opening_request],
    done_when=["this scenario's workspace effects are in place"],
)
await scenario_work.start()""",
    opening_reference=True,
)

CLOSE_GROUNDED_WORK_PROGRAM = execute_python_turn(
    "Closing the commitment this scenario opened.",
    """await scenario_work.cancel()""",
)

GROUNDED_WORK_PRELUDE: tuple[ExecutePythonTurn, ...] = (
    OBSERVE_INPUT_PROGRAM,
    _COMMIT_PROGRAM,
)
GROUNDED_WORK_PRELUDE_STEPS = len(GROUNDED_WORK_PRELUDE)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Return only the fixed observation file-write/show and work.create/start CodeRuns; scenario-supplied programs are combined and checked by the separate caller.",
)
def _grounded_work_prelude() -> tuple[ExecutePythonTurn, ...]:
    return GROUNDED_WORK_PRELUDE


def grounded_programs(
    *programs: ExecutePythonTurn,
) -> tuple[ExecutePythonTurn, ...]:
    """Open the commitment these scenarios use, then run their CodeRuns.

    Scenario CodeRun numbers shift by `GROUNDED_WORK_PRELUDE_STEPS` and by
    nothing else. Closing is left to the caller rather than inserted here,
    because only the caller knows where it belongs. Place
    `CLOSE_GROUNDED_WORK_PROGRAM` before the reporting CodeRun, or let the
    scenario complete `scenario_work` itself.
    """

    if not programs:
        raise ValueError("grounded_programs: at least one scenario CodeRun is required")
    return (*_grounded_work_prelude(), *programs)


__all__ = [
    "CLOSE_GROUNDED_WORK_PROGRAM",
    "GROUNDED_WORK_PRELUDE",
    "GROUNDED_WORK_PRELUDE_STEPS",
    "OBSERVE_INPUT_PROGRAM",
    "grounded_programs",
]
