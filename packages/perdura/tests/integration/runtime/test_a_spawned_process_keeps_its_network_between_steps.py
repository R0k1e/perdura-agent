"""A process a Shell session spawned keeps its network while the Agent is parked.

A real Host runs a scripted Agent that spawns a command polling a local origin
until the origin tells it to stop, then parks. The command is the session's own
work: it keeps polling after the CodeRun that spawned it has ended, a later spawn
that exits does not cut it, and its exit wakes the Agent once.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.grounded_work_prelude import (
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
    wait_for_parked,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.polling_origin import PollingOrigin
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.work")

_COLLECT = execute_python_turn(
    "Collecting the finished command.",
    """result = await invocation
assert result["exit_code"] == 0, result
await session.close()
await scenario_work.complete()
code = result["exit_code"]""",
)
_RETURN = execute_python_turn("Returning its exit code.", return_expression("code"))
# The prelude, the spawn, the collection and the return.
_CODE_RUNS = GROUNDED_WORK_PRELUDE_STEPS + 3


def _poll_until_stop(port: int) -> str:
    # A shell loop: one request per pass, ending once the origin answers `stop`.
    return (
        f"until curl --silent --max-time 5 http://0.0.0.0:{port}/poll "
        "| grep -q stop; do sleep 0.25; done"
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds fixed provider programs that spawn one shell loop against a local fixture origin; no dependency or launch environment is changed.",
)
def _spawn_and_park(port: int, *, then_a_short_spawn: bool):
    short = (
        "short = session.spawn(['true'], timeout=30)\n" if then_a_short_spawn else ""
    )
    return execute_python_turn(
        "Spawning the poller, then waiting.",
        "session = await shell.new_session()\n"
        f"invocation = session.spawn(['sh', '-c', {_poll_until_stop(port)!r}], "
        "timeout=120)\n"
        f"{short}"
        f"{PARK_PROGRAM}",
    )


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Poll until told to stop.",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    context_id = str(created.unwrap().context_id)
    await wait_for_parked(host_server_state(host.app), context_id=context_id)
    return context_id


async def _completion(host: LaneHost, context_id: str) -> dict:
    ended = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: len(state.code_runs.settled) >= _CODE_RUNS
        and parked(state)
        and run_outcome(state).status is not RunOutcomeStatus.PENDING,
        what="the Agent's woken inference to end",
    )
    outcome = run_outcome(ended)
    return {"status": outcome.status.value, "output": outcome.output}


async def _polls_while_parked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, then_a_short_spawn: bool
) -> dict:
    with PollingOrigin() as origin:
        turns = grounded_programs(
            _spawn_and_park(origin.port, then_a_short_spawn=then_a_short_spawn),
            _COLLECT,
            _RETURN,
        )
        async with scripted_inference(tmp_path, monkeypatch, turns):
            async with open_lane_host(tmp_path) as host:
                context_id = await _create(host, "spawned-poller")
                before = origin.hits
                assert await anyio.to_thread.run_sync(
                    origin.wait_for_hits, before + 4, 60
                )
                origin.message = "stop"
                return await _completion(host, context_id)


@pytest.mark.anyio
async def test_a_spawned_command_keeps_polling_while_the_agent_is_parked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _polls_while_parked(tmp_path, monkeypatch, then_a_short_spawn=False)

    assert (report["status"], report["output"]) == ("returned", 0)


@pytest.mark.anyio
async def test_a_spawn_that_exits_does_not_cut_an_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _polls_while_parked(tmp_path, monkeypatch, then_a_short_spawn=True)

    assert (report["status"], report["output"]) == ("returned", 0)
