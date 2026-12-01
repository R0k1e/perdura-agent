"""A `_work` WorkItem bind is the public name; last public delete cancels.

Every test here drives the real public Context API on the worker lane Host, its
scripted inference peer, and a real sandbox subprocess.
"""

from __future__ import annotations

import anyio
import pytest
from helpers.http_app import read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
)
from perdura.sdk import ContextId

_OPEN_ON_PRIVATE = execute_python_turn(
    "Opening one WorkItem on _work.",
    """_work = await work.create(
    goal="Alpha task.",
    refs=[me.context],
    done_when=["the alpha task is done"],
)
await _work.start()""",
)

_DELETE_PUBLIC = execute_python_turn(
    "Deleting the last public name.",
    """del _work""",
)

_RETURN_DONE = execute_python_turn(
    "Returning after the item was cancelled.",
    '''return "done"''',
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_private_bind_is_callable_under_its_public_name(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load(
        (
            _OPEN_ON_PRIVATE,
            execute_python_turn(
                "Completing through _work.",
                '''await _work.complete()
return "done"''',
            ),
        )
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(
            host.sdk,
            "private bind keeps a public name",
            permissions=owned_context_permissions(),
        )
    assert inference.request_count == 2

    assert run.output == "done"
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert [step.status for step in steps] == [
        "completed",
        "completed",
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_last_public_delete_cancels_so_a_later_return_ends_the_run(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load((_OPEN_ON_PRIVATE, _DELETE_PUBLIC, _RETURN_DONE))
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(
            host.sdk,
            "last public delete cancels",
            permissions=owned_context_permissions(),
        )
    assert inference.request_count == 3

    assert run.output == "done"
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert [step.status for step in steps] == [
        "completed",
        "completed",
        "completed",
    ]


pytestmark = pytest.mark.contract_family("runtime.work")
