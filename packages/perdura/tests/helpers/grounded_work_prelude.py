"""The Steps a Run takes before a scenario's WorkItem is admitted.

A scenario whose subject is something else -- a check run, a trace
identity, a Step settlement -- still opens a WorkItem when the scenario
needs one, so the Steps that do it live here once rather than being
retyped, slightly differently, in every scenario. A workspace write does
not require one. `work.create` takes the refs the caller passes; this
prelude cites one observation it just made.

`OBSERVE_INPUT_PROGRAM` writes into the Context private directory and reads it
through `show`. A later Step that needs a Message ref cites the opening brief
at `OBSERVED_REF`.

`GROUNDED_WORK_PRELUDE` adds the commit Step for scenarios that open a
WorkItem; add `GROUNDED_WORK_PRELUDE_STEPS` to any Step index such a test
asserts on, and insert `CLOSE_GROUNDED_WORK_PROGRAM` before the Step that
returns, since a Run cannot finish while a WorkItem it opened is non-terminal.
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

prelude_input = Path(me.agentdir) / f"prelude-input-{me.step}.txt"
prelude_input.write_text("one observed input\\n", encoding="utf-8")
await show(path=str(prelude_input))""",
)

OBSERVED_REF = "me.mailbox[0][0]"
"""The opening-brief Mailbox coordinate a later Step can cite as a ref."""

_COMMIT_PROGRAM = execute_python_turn(
    "Committing to the work this scenario performs.",
    f"""scenario_work = await work.create(
    goal="Perform this scenario's own workspace effects.",
    refs=[{OBSERVED_REF}],
    done_when=["this scenario's workspace effects are in place"],
)
await scenario_work.start()""",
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
    reason="Return only the fixed observation file-write/show and work.create/start Steps; scenario-supplied programs are combined and checked by the separate caller.",
)
def _grounded_work_prelude() -> tuple[ExecutePythonTurn, ...]:
    return GROUNDED_WORK_PRELUDE


def grounded_programs(
    *programs: ExecutePythonTurn,
) -> tuple[ExecutePythonTurn, ...]:
    """Open the commitment these scenarios use, then run their Steps.

    Scenario Step indices shift by `GROUNDED_WORK_PRELUDE_STEPS` and by
    nothing else. Closing is left to the caller rather than inserted here,
    because only the caller knows where it belongs: a Run cannot finish
    while a WorkItem it opened is still non-terminal. A close does not block
    a later workspace write. One placed across a `suspend()` would cancel the
    item the woken Step completes. Place `CLOSE_GROUNDED_WORK_PROGRAM` as the
    Step before the returning one, or let the scenario complete
    `scenario_work` itself.
    """

    if not programs:
        raise ValueError("grounded_programs: at least one scenario Step is required")
    return (*_grounded_work_prelude(), *programs)


__all__ = [
    "CLOSE_GROUNDED_WORK_PROGRAM",
    "GROUNDED_WORK_PRELUDE",
    "GROUNDED_WORK_PRELUDE_STEPS",
    "OBSERVED_REF",
    "OBSERVE_INPUT_PROGRAM",
    "grounded_programs",
]
