"""CodeRuns the Host's stop interrupted are read by one inference after its start.

Two CodeRuns run in the background when the Host stops. Each settles
interrupted, and says the Host stopped. The next start wakes the Agent once:
one inference reads both settlements, instead of one inference each that
would tell the same thing.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CodeRunOutcome,
    InferencePhase,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, MessageId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RUNS_ON = "import asyncio\nawait asyncio.Event().wait()"


def _settlements(state: ContextState) -> tuple[MessageId, ...]:
    # A settlement read by an ended inference has settled as an input; its
    # key still names it.
    return tuple(
        sorted(
            {
                *(
                    entry.message_id
                    for entry in state.inbox.entries
                    if entry.name == CODE_RUN_SETTLED
                ),
                *(
                    key[0]
                    for key in state.inbox.settled_key_set()
                    if key[3] == CODE_RUN_SETTLED
                ),
            }
        )
    )


def _both_read(state: ContextState) -> bool:
    """Both settlements are read and no inference is left to run."""

    settlements = _settlements(state)
    return (
        len(settlements) == 2
        and all(state.code_runs.admissions_reading(item) for item in settlements)
        and state.code_runs.active_inference() is None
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
                predicate=lambda state: len(state.code_runs.running) == 2
                and state.code_runs.active_inference() is None,
                what="both jobs to run after the inference ended",
            )
    async with scripted_inference(
        root, monkeypatch, ("Both jobs stopped with the Host.", "Nothing more.")
    ) as inference:
        async with open_lane_host(root) as host:
            # The Context opens with the Host's start and settles what ran.
            await host_server_state(host.app).services.runtime.current(
                ContextId(context)
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=_both_read,
                what="an inference to read both interrupted jobs",
            )
            settled = state.code_runs.settled
            assert [code.outcome for code in settled] == [
                CodeRunOutcome.INTERRUPTED,
                CodeRunOutcome.INTERRUPTED,
            ]
            assert {code.detail for code in settled} == {
                "The Host stopped while this CodeRun ran"
            }
            (_, read) = state.code_runs.admissions
            assert read.lifecycle is not None
            assert read.lifecycle.phase is InferencePhase.SUCCEEDED
            assert set(_settlements(state)) == {
                read.origin.input_message_id,
                *read.additional_input_ids,
            }
            # The second turn is spare: a second wake would take it.
            assert inference.unserved_turns == 1
