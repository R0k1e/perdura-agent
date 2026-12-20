"""A Step's recorded changes state what its code did to the values it holds.

A real Agent run mutates a dict far past the length of a value excerpt, so the
excerpts on both sides read the same, then rebinds it to an equal value.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.http_app import read_test_context_state
from helpers.queued_inference import SCRIPTED_MODEL_ID, execute_python_turn
from helpers.tool_sandbox_lane_support import (
    scripted_agent_host,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.namespace")

_BUILD = """
analysis = {f"key_{index:04d}": "x" * 40 for index in range(500)}
analysis["total_lines"] = 0
untouched = 1
"""
_MUTATE_PAST_THE_EXCERPT = """
analysis.update({"key_0499": "changed"})
analysis["total_lines"] += 1
fresh = 2
"""
_REBIND_TO_AN_EQUAL_VALUE = """
analysis = dict(reversed(list(analysis.items())))
untouched = 1
"""
_REMOVE_AND_RETURN = """
del fresh
return "done"
"""


@pytest.mark.anyio
async def test_in_place_changes_are_counted_and_equal_values_are_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_agent_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=(
            execute_python_turn("Build the analysis.", _BUILD),
            execute_python_turn("Mutate it in place.", _MUTATE_PAST_THE_EXCERPT),
            execute_python_turn("Rebind it to an equal.", _REBIND_TO_AN_EQUAL_VALUE),
            execute_python_turn("Remove and return.", _REMOVE_AND_RETURN),
        ),
    ) as (client, _inference):
        created = await client.contexts.create(
            ContextCreateRequest(
                instructions="change a large value in place",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=[],
                ),
            ),
            idempotency_key=IdempotencyKey("in-place-change"),
        )
        assert isinstance(created, Success), created
        completion = await wait_for_context_completion(
            client, SDKContextIdentity(created.unwrap().context_id)
        )
        assert isinstance(completion, Success), completion
        run = completion.unwrap()
        assert run.status is RunOutcomeStatus.RETURNED, run

        context_id = ContextId(run.context_id)
        state = await read_test_context_state(store_root, context_id)

    counts = [
        step.execution.namespace_change_counts
        for step in state.steps
        if step.execution is not None
    ]
    assert [count.variables for count in counts if count is not None] == [2, 2, 0, 1]
