"""CodeRuns the Host's stop interrupted are read by one inference after its start.

Two CodeRuns run in the background when the Host stops. Each settles
interrupted, and says the Host stopped. The next start wakes the Agent once:
one inference reads both settlements, instead of one inference each that
would tell the same thing.
"""

from pathlib import Path

import anyio
import pytest
from helpers.context_view import ContextView, view_context
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    InferencePhase,
)
from perdura.primitive.identities import ContextId, MessageId

pytestmark = pytest.mark.anyio

_RUNS_ON = """import asyncio
import uuid
(me.agentdir / f"{uuid.uuid4()}.begun").touch()
await asyncio.Event().wait()"""


def _settlements(state: ContextView) -> tuple[MessageId, ...]:
    # A settlement read by an ended inference has settled as an input; its
    # key still names it.
    return tuple(
        sorted(
            {
                *(
                    entry.message_id
                    for entry in state.open_inputs
                    if entry.name == CODE_RUN_SETTLED
                ),
                *(
                    message_id
                    for name, message_id in state.ended_input_ids
                    if name == CODE_RUN_SETTLED
                ),
            }
        )
    )


def _both_read(state: ContextView) -> bool:
    """Both settlements are read and no inference is left to run."""

    settlements = _settlements(state)
    return (
        len(settlements) == 2
        and all(state.inferences_reading(item) for item in settlements)
        and state.active_inference is None
    )


async def test_two_interrupted_code_runs_wake_one_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    first = (
        code_tool_turn("Start the first job.", _RUNS_ON, background=True),
        code_tool_turn("Start the second job.", _RUNS_ON, background=True),
        "Both jobs run.",
    )
    async with scripted_inference(root, monkeypatch, first):
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start two jobs")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.running_code) == 2
                and state.active_inference is None,
                what="both jobs to run after the inference ended",
            )
            agentdir = context_shared_root(root, ContextId(context))
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(tuple(agentdir.glob("*.begun"))) < 2:
                    await anyio.sleep(0.05)
    async with scripted_inference(
        root, monkeypatch, ("Both jobs stopped with the Host.", "Nothing more.")
    ) as inference:
        async with open_lane_host(root) as host:
            # The Context opens with the Host's start and settles what ran.
            await view_context(
                host_server_state(host.app).services.runtime, ContextId(context)
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_both_read,
                what="an inference to read both interrupted jobs",
            )
            settled = state.code_run_ends
            assert [code.outcome for code in settled] == [
                CodeRunOutcome.INTERRUPTED,
                CodeRunOutcome.INTERRUPTED,
            ]
            # A claimed CodeRun may not have begun when the Host stops.
            assert {code.detail for code in settled} <= {
                "The Host stopped while this CodeRun ran",
                "The Host stopped before this code started",
            }
            (_, read) = state.inferences
            assert read.lifecycle is not None
            assert read.lifecycle.phase is InferencePhase.SUCCEEDED
            assert set(_settlements(state)) == {
                read.origin.input_message_id,
                *read.additional_input_ids,
            }
            # The second turn is spare: a second wake would take it.
            assert inference.unserved_turns == 1
