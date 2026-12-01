"""A return that is not taken fails its Step where it stands, through the public Run API.

A block with unread output runs; its effects stand; its `return` fails the
Step at its own line, and the next Step is shown the value it would have
carried. The test drives the real public Run API against a real instance, a
real scripted inference peer, a real sandbox subprocess and a real Context
MessageLog, and reads what the next Step was shown through the Dashboard's
exact recorded context. Which return blocks are taken is decided on the Step
body's tree, and is held at that layer by the canonical-code unit tests.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.http_app import (
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    scripted_agent_host,
)
from perdura.primitive.identities import ContextId

_MIXED_PROGRAM = execute_python_turn(
    "Doing the work and returning it in one block.",
    """report = {"flight": "AA1", "seats": 3}
print("checked")
return report""",
)

_RETURN_REPORT_PROGRAM = execute_python_turn(
    "Returning the value the previous Step bound.",
    """return report""",
)


@pytest.mark.anyio
async def test_a_mixed_return_fails_at_its_line_and_the_next_block_returns_the_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(_MIXED_PROGRAM, _RETURN_REPORT_PROGRAM),
    ) as (client, inference):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            run = await execute_agent_program(client, "return in a mixed block")
        assert inference.request_count == 2

        assert run.output == {"flight": "AA1", "seats": 3}

        steps = await read_test_context_steps(store_root, ContextId(run.context_id))
        assert [step.status for step in steps] == ["partial", "completed"]

        context = await read_test_context_step_context(
            store_root, ContextId(run.context_id), steps[1].step_id
        )
        result = context.full_context[-2].content
        assert isinstance(result, str)
        assert steps[0].error is not None
        assert "checked" in result
        assert '{"flight": "AA1", "seats": 3}' in result
        assert all(not step.tool_calls for step in steps[:1])


pytestmark = pytest.mark.contract_family("runtime.execution")
