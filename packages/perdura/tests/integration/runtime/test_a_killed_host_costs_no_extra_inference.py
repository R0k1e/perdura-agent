"""A Host killed at any point of its work asks the model nothing unneeded.

The Host is killed while an inference asks the model, while it waits for its
code, while code runs in the background and while a message waits. The next
start answers every input with one inference, and runs no other. Code that ran
on after its inference ended is read beside the message that waited.
"""

import asyncio
import json
from multiprocessing.connection import Connection
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    scripted_inference,
)
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.infra.runtime.execution import code_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.definitions import ADMIT_CONVERSATION_INFERENCE
from perdura.kernel.context.state import ContextState

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RUNS_ON = "import asyncio\nawait asyncio.Event().wait()"
_WAITS = code_tool_turn("Start the job.", _RUNS_ON)
_RUNS_BESIDE = code_tool_turn("Start the job.", _RUNS_ON, background=True)

# The turns the model serves before the Host is killed.
_CUTS: dict[str, tuple[ScriptedTurn, ...]] = {
    "request": (),
    "code": (_WAITS,),
    "background": (_RUNS_BESIDE,),
    "message": (_RUNS_BESIDE, "The job runs."),
}


def _host_until_cut(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        prompt = code_inference.record_inference_prompt
        submit = ContextCommandAdmission.submit_held

        async def prompted(*args, **kwargs):
            await prompt(*args, **kwargs)
            if cut == "request" or (cut == "background" and kwargs["turn"] == 1):
                hold_host_at_cut(connection, b"")

        async def submitted(self, context_id, command, **kwargs):
            if (
                cut == "message"
                and command.name == ADMIT_CONVERSATION_INFERENCE
                and (
                    await host_state().services.runtime.current(context_id)
                ).code_runs.admissions
            ):
                hold_host_at_cut(connection, b"")
            return await submit(self, context_id, command, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(code_inference, "record_inference_prompt", prompted)
            patch.setattr(ContextCommandAdmission, "submit_held", submitted)
            async with open_lane_host(root) as host:

                def host_state():
                    return host_server_state(host.app)

                context = await personal_context_id(host)
                await post_directed_message(host, context, "Start the job")
                await wait_for_context_state(
                    host_state(),
                    context_id=context,
                    predicate=lambda state: bool(state.code_runs.running)
                    and (cut == "code" or state.code_runs.active_inference() is None),
                    what="the job to run",
                )
                if cut == "code":
                    hold_host_at_cut(connection, b"")
                await post_directed_message(host, context, "And now?")
                await asyncio.Event().wait()

    asyncio.run(run())


_SPARE = "Nothing more."
_LAST = "Anything else?"
_HOST_STOPPED = "The Host stopped while this CodeRun ran"


def _idle(state: ContextState) -> bool:
    return (
        state.code_runs.active_inference() is None
        and not state.code_runs.pending
        and not any(item.unowned and item.channel_id for item in state.inbox.entries)
        and bool(state.code_runs.admissions)
    )


async def _answered(host: LaneHost) -> ContextState:
    """The Context once nothing waits, and once more input would have woken it."""

    context = await personal_context_id(host)
    services = host_server_state(host.app)
    await wait_for_context_state(
        services, context_id=context, predicate=_idle, what="every input to be answered"
    )
    # A later message closes the observation: whatever still waited to wake an
    # inference is read beside it or before it.
    last = await post_directed_message(host, context, _LAST)
    return await wait_for_context_state(
        services,
        context_id=context,
        predicate=lambda state: _idle(state) and answered(state, last),
        what="the closing message to be answered",
    )


async def _require_one_inference_each(
    state: ContextState, inference: QueuedInferenceServer, *, asked: int
) -> None:
    """One inference for each message asked and the closing one, and no other."""

    admissions = state.code_runs.admissions
    assert len(admissions) == asked + 1
    assert all(
        item.lifecycle is not None and item.lifecycle.phase is InferencePhase.SUCCEEDED
        for item in admissions
    )
    # The closing message finds nothing else to read.
    assert admissions[-1].additional_input_ids == ()
    assert inference.unserved_turns == 0
    told = [
        payload
        for payload in map(json.dumps, inference.received_payloads)
        if _HOST_STOPPED in payload
    ]
    # Code that ran at the kill is told; one test cut kills before any ran.
    assert bool(told) is bool(state.code_runs.settled)
    assert all(
        item.outcome is CodeRunOutcome.INTERRUPTED for item in state.code_runs.settled
    )


@pytest.mark.parametrize("cut", _CUTS)
async def test_a_killed_host_costs_no_extra_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = tmp_path / "instance"
    before = _CUTS[cut]
    async with scripted_inference(
        root, monkeypatch, (*before, "Done.", _SPARE)
    ) as inference:
        await kill_host_at_cut(_host_until_cut, root, cut)
        async with open_lane_host(root) as host:
            state = await _answered(host)
            await _require_one_inference_each(
                state, inference, asked=2 if cut == "message" else 1
            )


async def test_a_stopped_host_costs_no_extra_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root, monkeypatch, (_WAITS, "Done.", _SPARE)
    ) as inference:
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start the job")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.running),
                what="the job to run",
            )
        async with open_lane_host(root) as host:
            await _require_one_inference_each(await _answered(host), inference, asked=1)
