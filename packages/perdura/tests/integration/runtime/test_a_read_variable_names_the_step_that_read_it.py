"""A variable one Step binds and a later Step reads names the reading Step.

A Run on the worker lane Host binds a value in its first Step and reads it in its second. The
sandbox observes the read; the exact Run's recorded namespace view answers, for that
variable, the Step that read it.
"""

from __future__ import annotations

import pytest
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.recorded_run import run_and_record
from perdura.sdk import ContextExecutionStatus

pytestmark = [
    pytest.mark.xdist_group("read-variable-names-its-step"),
    pytest.mark.contract_family("runtime.mailbox"),
]

_BIND = execute_python_turn(
    "Binding the inventory.", 'inventory = {"bolts": 3, "nuts": 4}'
)
_READ = execute_python_turn("Reading the inventory.", 'bolt_count = inventory["bolts"]')
_QUIET = execute_python_turn("Touching neither name.", "unrelated = 1")
_RETURN = execute_python_turn("Returning.", 'return "done"')


@pytest.mark.asyncio(loop_scope="session")
async def test_the_namespace_index_names_the_step_that_read_a_variable(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    run = await run_and_record(
        host,
        lane_inference,
        (_BIND, _READ, _QUIET, _RETURN),
        task="bind a value, then read it",
    )

    assert run.result.execution_status is ContextExecutionStatus.IDLE, (
        run.result.execution_error
    )
    row = await run.step_context(run.steps()[-1].step_id)
    assert row.variable_attribution is not None
    attribution = {entry.public_path: entry for entry in row.variable_attribution}

    inventory = attribution["inventory"]
    assert inventory.created is not None
    read_indexes = tuple(step.step_seq for step in inventory.read_steps)
    assert len(read_indexes) == 1, attribution
    (read_index,) = read_indexes
    # The read is recorded with the same Step-boundary convention as the
    # write: one observation, taken after the reading Step, states both the
    # name it bound and the name it read.
    assert attribution["bolt_count"].created is not None
    assert read_index == attribution["bolt_count"].created.step_seq
    assert read_index > inventory.created.step_seq
    assert attribution["bolt_count"].read_steps == ()
