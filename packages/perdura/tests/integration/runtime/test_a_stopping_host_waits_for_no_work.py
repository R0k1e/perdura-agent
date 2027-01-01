"""A Host that is asked to stop leaves running code and a build to the next start."""

import os
import shutil
from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    converse,
    permitted_personal_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import ScriptedTurn, code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.infra.persistence.instance.store_layout import (
    instance_task_environments_root,
)
from perdura.infra.runtime.stop_budget import (
    HOST_STOP_CONTEXT_UNWIND_CEILING_SECONDS,
    HOST_STOP_DEADLINE_SECONDS,
)
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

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


class _SpentStop(ShutdownClock):
    """A stop with no time left from the moment it is asked for."""

    def __init__(self) -> None:
        super().__init__()
        self._spent = False

    def mark(self) -> None:
        super().mark()
        self._spent = True

    def remaining(self, shutdown_deadline: float) -> float:
        return 0.0 if self._spent else super().remaining(shutdown_deadline)


def _last_inference_phase(state: ContextView) -> InferencePhase | None:
    admissions = state.inferences
    if not admissions or admissions[-1].lifecycle is None:
        return None
    return admissions[-1].lifecycle.phase


async def _until(path: Path) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not path.exists():
            await anyio.sleep(0.02)


async def _settled(host: LaneHost, context_id: str, count: int) -> ContextView:
    state = host_server_state(host.app)
    # The first read after a start opens the Context.
    await view_context(state.services.runtime, ContextId(context_id))
    return await wait_for_context_state(
        state,
        context_id=context_id,
        predicate=lambda current: (
            len(current.code_run_ends) == count
            and current.active_inference is None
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
    (settled,) = state.code_run_ends
    assert settled.outcome is CodeRunOutcome.INTERRUPTED
    assert "interrupted" in str(request)
    assert mark.read_text() == "x"


@pytest.mark.parametrize("fails", [False, True], ids=["result", "error"])
async def test_code_finishing_during_shutdown_keeps_its_end_and_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    store = tmp_path / "instance"
    clock = ShutdownClock()
    end = "raise ValueError('ledger does not balance')" if fails else "balance"
    turn = code_tool_turn(
        "Check the ledger.",
        "from pathlib import Path\n"
        "balance = 42\n"
        "with (Path(me.agentdir) / 'mark').open('a') as ledger:\n"
        "    ledger.write(str(balance))\n"
        "while not (Path(me.agentdir) / 'release').exists():\n"
        "    pass\n" + end,
        wait=_WINDOW_SECONDS,
    )
    read = code_tool_turn(
        "Inspect the balance.",
        "(Path(me.agentdir) / 'result').write_text(str(globals().get('balance')))",
    )
    async with scripted_inference(
        store, monkeypatch, (turn, read, "Seen.")
    ) as provider:

        async def release() -> None:
            await clock.provider_stop.wait()
            (private / "release").touch()

        async with anyio.create_task_group() as group:
            async with open_lane_host(store, shutdown_clock=clock) as host:
                context_id = await permitted_personal_context(host)
                private = context_shared_root(store, ContextId(context_id))
                await post_directed_message(host, context_id, "Check the ledger.")
                await _until(private / "mark")
                group.start_soon(release)
        async with open_lane_host(store) as host:
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda view: bool(view.code_run_ends)
                and not view.open_code_runs
                and view.active_inference is None,
                what="the ledger and the next reading to settle",
            )
        assert (private / "mark").read_text() == "42"
        first = state.code_run_ends[0]
        if fails:
            assert first.outcome is CodeRunOutcome.FAILED, first.detail
            assert "ledger does not balance" in str(first.traceback)
            assert "ledger does not balance" in str(provider.received_payloads[1])
        else:
            assert first.outcome is CodeRunOutcome.SUCCEEDED, first.detail
            assert first.value_excerpt == "42"
        assert len(state.code_run_ends) == 2
        assert (private / "result").read_text() == "42"
        assert len(provider.received_payloads) == 3


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed echo command waits for approval and is never admitted.",
)
async def test_stopping_an_approval_wait_interrupts_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    work = code_tool_turn(
        "Request approval.",
        'await shell.external(["/bin/echo", "one"], justification="Print one.", cwd=me.workspace)',
        wait=_WINDOW_SECONDS,
    )
    async with scripted_inference(
        root, monkeypatch, (work, "It was interrupted.")
    ) as inference:
        async with open_lane_host(root) as host:
            context = await permitted_personal_context(host)
            await post_directed_message(host, context, "Print one")
            waiting = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: any(
                    isinstance(item.content, InteractionRequestContent)
                    and isinstance(item.content.request, ApprovalRequest)
                    for item in state.messages
                ),
                what="the approval card",
            )
            assert waiting.open_code_runs
        async with open_lane_host(root) as host:
            recovered = await _settled(host, context, 1)
            (ended,) = recovered.code_run_ends
            assert ended.outcome is CodeRunOutcome.INTERRUPTED
            assert ended.stopped_by_host
            assert "interrupted" in str(inference.received_payloads[-1])
            assert len(inference.received_payloads) == 2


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
    assert [item.outcome for item in state.code_run_ends] == [
        CodeRunOutcome.INTERRUPTED,
        CodeRunOutcome.SUCCEEDED,
    ]


async def test_a_stop_with_no_time_left_releases_what_needs_no_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A busy machine can use the whole budget before any memory is released."""

    store = tmp_path / "instance"
    async with scripted_inference(store, monkeypatch, ("Hello.", "Hello again.")):
        async with open_lane_host(store, shutdown_clock=_SpentStop()) as host:
            context_id = await permitted_personal_context(host)
            await converse(host, context_id, "Hello")
        async with open_lane_host(store) as host:
            await converse(host, context_id, "Hello after the stop")
