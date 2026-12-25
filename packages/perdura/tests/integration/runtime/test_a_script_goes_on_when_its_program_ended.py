"""A scripted provider gives its next program once the one before it ended.

The product's own window is closed at once here, as on a machine so slow that
every program outlives it. A script of several programs still runs in its
order, and a program that never ends fails the wait of its test by name.
"""

from pathlib import Path

import pytest
from helpers import context_completion, host_context_observation
from helpers.context_completion import RunOutcomeStatus, wait_for_store_outcome
from helpers.conversation_runs import converse, personal_context_id
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.app import code_run_submission
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

# Enough for a started Host to reach the code; the code itself never ends.
_SHORT_BACKSTOP_SECONDS = 8.0


async def test_a_program_reads_what_the_slow_one_before_it_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(code_run_submission, "DEFAULT_CODE_WAIT_SECONDS", 0.0)
    turns = (
        execute_python_turn(
            "Bind late.", "import asyncio\nawait asyncio.sleep(1)\nfirst = 20"
        ),
        execute_python_turn(
            "Bind late again.", "await asyncio.sleep(1)\ntotal = first + 21"
        ),
        execute_python_turn("Report.", return_expression("total")),
    )
    async with (
        scripted_inference(tmp_path, monkeypatch, turns) as inference,
        open_lane_host(tmp_path) as host,
    ):
        context = await personal_context_id(host)
        await converse(host, context, "Add them")
        outcome = await wait_for_store_outcome(tmp_path, ContextId(context))
        assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
        assert outcome.output == 41
        assert inference.exhausted_requests == 0


async def test_a_program_that_never_ends_is_named_by_the_wait_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Wait for ever.",
            "import asyncio\nnever_set = asyncio.Event()\nawait never_set.wait()",
        ),
    )
    async with (
        scripted_inference(tmp_path, monkeypatch, turns),
        open_lane_host(tmp_path) as host,
    ):
        context = await personal_context_id(host)
        for waits in (host_context_observation, context_completion):
            monkeypatch.setattr(
                waits, "RUNTIME_OBSERVATION_BUDGET_SECONDS", _SHORT_BACKSTOP_SECONDS
            )
        with pytest.raises(AssertionError, match=r"has not ended: .*never_set\.wait"):
            await converse(host, context, "Wait for ever")
        with pytest.raises(AssertionError, match=r"has not ended: .*never_set\.wait"):
            await wait_for_store_outcome(tmp_path, ContextId(context))
