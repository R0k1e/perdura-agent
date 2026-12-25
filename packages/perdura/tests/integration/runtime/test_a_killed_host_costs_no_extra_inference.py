"""A Host killed at any point of its work asks the model nothing unneeded.

The Host is killed while an inference asks the model, while it waits for its
code, before that code starts, while code runs in the background and while a
message waits. The next
start answers every input with one inference, and runs no other. Code that ran
on after its inference ended is read beside the message that waited.
"""

import asyncio
import json
from multiprocessing.connection import Connection
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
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
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.execution import code_inference
from perdura.infra.runtime.execution.code_inference import RegistryCodeInference
from perdura.kernel.context.code_run_definitions import CLAIM_CODE_RUN
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase
from perdura.kernel.context.commands import ADMIT_CONVERSATION_INFERENCE

pytestmark = pytest.mark.anyio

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
_ENDS_AT_ONCE = code_tool_turn("Count.", "print('counted', 6 * 7)")


def _host_until_cut(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        prompt = code_inference.record_inference_prompt
        submit = ContextCommandAdmission.submit_held
        supervised = ContextSupervisor.submit

        async def prompted(*args, **kwargs):
            await prompt(*args, **kwargs)
            if cut == "request" or (cut == "background" and kwargs["turn"] == 1):
                hold_host_at_cut(connection, b"")

        async def claimed(self, context_id, command, **kwargs):
            if cut == "unclaimed" and command.name == CLAIM_CODE_RUN:
                hold_host_at_cut(connection, b"")
            return await supervised(self, context_id, command, **kwargs)

        async def submitted(self, context_id, command, **kwargs):
            if (
                cut == "message"
                and command.name == ADMIT_CONVERSATION_INFERENCE
                and (
                    await view_context(host_state().services.runtime, context_id)
                ).inferences
            ):
                hold_host_at_cut(connection, b"")
            return await submit(self, context_id, command, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(code_inference, "record_inference_prompt", prompted)
            patch.setattr(ContextCommandAdmission, "submit_held", submitted)
            patch.setattr(ContextSupervisor, "submit", claimed)
            async with open_lane_host(root) as host:

                def host_state():
                    return host_server_state(host.app)

                context = await personal_context_id(host)
                await post_directed_message(host, context, "Start the job")
                await wait_for_context_state(
                    host_state(),
                    context_id=context,
                    predicate=lambda state: bool(state.running_code)
                    and (cut == "code" or state.active_inference is None),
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
# A stop may come between the claim of the code and its start.
_HOST_STOPPED_FIRST = "The Host stopped before this code started"


def _idle(state: ContextView) -> bool:
    return (
        state.active_inference is None
        and not state.open_code_runs
        and not any(item.unowned and item.channel_id for item in state.open_inputs)
        and bool(state.inferences)
    )


async def _answered(host: LaneHost) -> ContextView:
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


def _require_one_inference_each(
    state: ContextView, inference: QueuedInferenceServer, *, asked: int
) -> None:
    """One inference for each message asked and the closing one, and no other."""

    _require_each_ran_once(state, inference, asked=asked)
    told = [
        payload
        for payload in map(json.dumps, inference.received_payloads)
        if _HOST_STOPPED in payload or _HOST_STOPPED_FIRST in payload
    ]
    # Code claimed at the stop is told; one test cut kills before any was.
    assert bool(told) is bool(state.code_run_ends)
    assert all(
        item.outcome is CodeRunOutcome.INTERRUPTED for item in state.code_run_ends
    )


def _require_each_ran_once(
    state: ContextView, inference: QueuedInferenceServer, *, asked: int
) -> None:
    admissions = state.inferences
    assert len(admissions) == asked + 1
    assert all(
        item.lifecycle is not None and item.lifecycle.phase is InferencePhase.SUCCEEDED
        for item in admissions
    )
    # The closing message finds nothing else to read.
    assert admissions[-1].additional_input_ids == ()
    assert inference.unserved_turns == 0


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
            _require_one_inference_each(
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
                predicate=lambda state: bool(state.running_code),
                what="the job to run",
            )
        async with open_lane_host(root) as host:
            _require_one_inference_each(await _answered(host), inference, asked=1)


async def test_code_that_ends_before_the_replay_asks_for_it_answers_its_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next start runs code nobody had claimed while its inference replays."""

    root = tmp_path / "instance"
    replay = RegistryCodeInference.complete
    async with scripted_inference(
        root, monkeypatch, (_ENDS_AT_ONCE, "Done.", _SPARE)
    ) as inference:
        await kill_host_at_cut(_host_until_cut, root, "unclaimed")
        async with open_lane_host(root) as host:

            async def after_the_code(self, **kwargs):
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=self.context_id,
                    predicate=lambda state: bool(state.code_run_ends),
                    what="the code to end before the replay",
                )
                return await replay(self, **kwargs)

            monkeypatch.setattr(RegistryCodeInference, "complete", after_the_code)
            state = await _answered(host)
        _require_each_ran_once(state, inference, asked=1)
        (code,) = state.code_run_ends
        assert code.outcome is CodeRunOutcome.SUCCEEDED
        assert any(
            "counted 42" in payload
            for payload in map(json.dumps, inference.received_payloads)
        )


@pytest.mark.parametrize("fails", ["before the request", "at the request"])
async def test_a_replay_that_fails_leaves_the_interrupted_code_to_the_next_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """Its inference never read how the code ended, so the next one does."""

    root = tmp_path / "instance"
    refusals = (400,) if fails == "at the request" else ()
    async with scripted_inference(
        root, monkeypatch, (_WAITS, *refusals, "Done.")
    ) as inference:
        await kill_host_at_cut(_host_until_cut, root, "code")
        if fails == "before the request":
            prompt = code_inference.record_inference_prompt
            broken = [True]

            async def prompted(*args, **kwargs):
                if broken and kwargs["turn"] == 1:
                    broken.clear()
                    raise RuntimeError("the replay cannot build its next request")
                await prompt(*args, **kwargs)

            monkeypatch.setattr(code_inference, "record_inference_prompt", prompted)
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            services = host_server_state(host.app)
            await wait_for_context_state(
                services, context_id=context, predicate=_idle, what="the replay to end"
            )
            last = await post_directed_message(host, context, _LAST)
            state = await wait_for_context_state(
                services,
                context_id=context,
                predicate=lambda state: _idle(state) and answered(state, last),
                what="the next message to be answered",
            )
        phases = [
            None if item.lifecycle is None else item.lifecycle.phase
            for item in state.inferences
        ]
        assert phases == [InferencePhase.FAILED, InferencePhase.SUCCEEDED]
        assert _HOST_STOPPED in json.dumps(inference.received_payloads[-1])
