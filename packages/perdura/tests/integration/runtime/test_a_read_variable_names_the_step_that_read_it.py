"""A variable one Step binds and a later Step reads names the reading Step.

A Run on the worker lane Host binds a value in its first Step and reads it in its second. The
sandbox observes the read and records it with the Step that read.
"""

from __future__ import annotations

import pytest
from helpers.context_completion import RunOutcomeStatus
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.recorded_run import run_and_record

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

    assert run.result.status is RunOutcomeStatus.RETURNED, run.result.error
    observations = [
        step.execution.namespace_observation
        for step in run.steps()
        if step.execution is not None
    ]
    reads = [
        "inventory" in observation.read_public_paths
        for observation in observations
        if observation is not None
    ]
    # One observation, taken after the reading Step, states the name it read.
    assert reads == [False, True, False, False]
