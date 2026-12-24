"""A Host that is asked to stop leaves running code and a build to the next start."""

import os
import shutil
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import ScriptedTurn, code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.persistence.instance.store_layout import (
    instance_task_environments_root,
)
from perdura.infra.runtime.stop_budget import (
    HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS,
    HOST_STOP_DEADLINE_SECONDS,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.contract_family("runtime.execution"), pytest.mark.anyio]

# The model waits for its code far longer than a Host may take to stop.
_WINDOW_SECONDS = 600.0
_AWAITING = code_tool_turn(
    "Work.",
    "from pathlib import Path\n"
    "with (Path(me.agentdir) / 'mark').open('a') as mark:\n"
    "    mark.write('x')\n"
    "import asyncio\n"
    "await asyncio.sleep(900)",
    wait=_WINDOW_SECONDS,
)
_COMPUTING = code_tool_turn(
    "Work.",
    "from pathlib import Path\n"
    "with (Path(me.agentdir) / 'mark').open('a') as mark:\n"
    "    mark.write('x')\n"
    "while True:\n"
    "    pass",
    wait=_WINDOW_SECONDS,
)
# Announces `uv venv`, the first command of a build, and never finishes it.
_HELD_UV = (
    '#!/bin/sh\nif [ "$1" = venv ]; then\n  : > "$0.building"\n'
    '  exec sleep 900\nfi\nexec "$0.real" "$@"\n'
)


def _last_inference_phase(state: ContextState) -> InferencePhase | None:
    admissions = state.code_runs.admissions
    if not admissions or admissions[-1].lifecycle is None:
        return None
    return admissions[-1].lifecycle.phase


async def _until(path: Path) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not path.exists():
            await anyio.sleep(0.02)


async def _settled(host: LaneHost, context_id: str, count: int) -> ContextState:
    state = host_server_state(host.app)
    # The first read after a start opens the Context.
    await state.services.runtime.snapshot(ContextId(context_id))
    return await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda current: (
            len(current.code_runs.settled) == count
            and current.code_runs.active_inference() is None
            and _last_inference_phase(current) is InferencePhase.SUCCEEDED
        ),
        what="the CodeRuns and the inference that read them to settle",
    )


def _left_of_the_stop(clock: ShutdownClock) -> float:
    """The part of the Host's stop budget its Contexts did not use."""

    used = HOST_STOP_DEADLINE_SECONDS - clock.remaining(HOST_STOP_DEADLINE_SECONDS)
    return HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS - used


@pytest.mark.parametrize("turn", [_AWAITING, _COMPUTING], ids=["awaiting", "computing"])
async def test_running_code_is_interrupted_by_the_stop(
    turn: ScriptedTurn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    clock = ShutdownClock()
    async with scripted_inference(store, monkeypatch, (turn,)):
        async with open_lane_host(store, shutdown_clock=clock) as host:
            context_id = await permitted_personal_context(host)
            mark = context_shared_root(store, ContextId(context_id)) / "mark"
            await post_directed_message(host, context_id, "Work.")
            await _until(mark)
        assert _left_of_the_stop(clock) > 0
    async with scripted_inference(store, monkeypatch, ("It was cut off.",)) as after:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id, 1)
        (request,) = after.received_payloads
    (settled,) = state.code_runs.settled
    assert settled.outcome is CodeRunOutcome.INTERRUPTED
    assert "interrupted" in str(request)
    assert mark.read_text() == "x"


async def test_an_unfinished_environment_build_is_left_to_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERDURA_TASK_ENVIRONMENT_CACHE_DIR", raising=False)
    store = tmp_path / "instance"
    real = shutil.which("uv")
    assert real is not None
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.with_name("uv.real").symlink_to(real)
    uv.write_text(_HELD_UV)
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{uv.parent}{os.pathsep}{os.environ['PATH']}")
    clock = ShutdownClock()
    turn = code_tool_turn("Add.", "print(40 + 2)", wait=_WINDOW_SECONDS)
    async with scripted_inference(store, monkeypatch, (turn,)):
        async with open_lane_host(store, shutdown_clock=clock) as host:
            context_id = await permitted_personal_context(host)
            await post_directed_message(host, context_id, "Add.")
            await _until(uv.with_name("uv.building"))
        assert _left_of_the_stop(clock) > 0
    assert not list(instance_task_environments_root(store).glob("*/environment"))
    uv.unlink()
    async with scripted_inference(store, monkeypatch, (turn, "It is 42.")) as after:
        async with open_lane_host(store) as host:
            state = await _settled(host, context_id, 2)
        assert "42" in str(after.received_payloads[-1])
    assert [item.outcome for item in state.code_runs.settled] == [
        CodeRunOutcome.INTERRUPTED,
        CodeRunOutcome.SUCCEEDED,
    ]
