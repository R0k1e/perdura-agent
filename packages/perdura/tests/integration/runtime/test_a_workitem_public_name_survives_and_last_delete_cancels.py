"""An underscore WorkItem binding works; native settlement needs an explicit cancel.

Every test here drives the real public Context API on the worker lane Host, its
scripted inference peer, and a real sandbox subprocess.
"""

from __future__ import annotations

import anyio
import pytest
from helpers.execution_path import native_execution
from helpers.http_app import read_test_context_state, read_test_context_steps
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    owned_context_permissions,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId as StoredContextId
from perdura.sdk import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_OPEN_ON_PRIVATE = execute_python_turn(
    "Opening one WorkItem on _work.",
    """_work = await work.create(
    goal="Alpha task.",
    refs=[opening_request],
    done_when=["the alpha task is done"],
)
await _work.start()""",
    opening_reference=True,
)

_DELETE_PUBLIC = execute_python_turn(
    "Deleting the last public name.",
    "work_id = _work.work_item_id\ndel _work" if native_execution() else "del _work",
)

_RETURN_DONE = execute_python_turn(
    "Returning after the item was cancelled.",
    (
        "restored = me.get(work_id)\n"
        "assert restored.phase == 'active'\n"
        "await restored.cancel()\n"
        if native_execution()
        else ""
    )
    + return_expression('"done"'),
)


@pytest.mark.asyncio(loop_scope="session")
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script creates a WorkItem, resolves its public binding and records a literal result; it launches no process or dependency installation.",
)
async def test_a_private_bind_is_callable_under_its_public_name(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load(
        (
            _OPEN_ON_PRIVATE,
            execute_python_turn(
                "Completing through _work.",
                "await _work.complete()\n" + return_expression('"done"'),
            ),
        )
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        run = await execute_agent_program(
            host.sdk,
            "private bind keeps a public name",
            permissions=owned_context_permissions(),
        )
    assert inference.request_count == 2 + int(native_execution())

    assert run.output == "done"
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert [step.status for step in steps] == [
        "succeeded",
        "succeeded",
    ]


@pytest.mark.asyncio(loop_scope="session")
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script creates a WorkItem, deletes its public binding, cancels and records a literal result; it launches no process or dependency installation.",
)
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
    assert inference.request_count == 3 + int(native_execution())

    assert run.output == "done"
    steps = await host.read(read_test_context_steps, ContextId(run.context_id))
    assert [step.status for step in steps] == [
        "succeeded",
        "succeeded",
        "succeeded",
    ]
    state = await host.read(read_test_context_state, StoredContextId(run.context_id))
    (item,) = state.work.items
    assert item.phase is WorkPhase.CANCELLED


pytestmark = pytest.mark.contract_family("runtime.work")
