"""A code window longer than an operation's deadline still ends cleanly.

The release that ends a waited code call is timed and given its deadline when
it is sent, not when the window opens. A message that arrives after the
operation deadline has passed ends the window, the inference goes on, the
question is answered, and the code that ran on settles in the background and
is read by the next inference: no inference fails on the way.
"""

from pathlib import Path

import anyio
import pytest
import yaml
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.infra.config.paths import instance_config_path
from perdura.kernel.context.code_run_state import CodeRunOutcome, InferencePhase

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

# Every Context command must be admitted within this long.
_OPERATION_SECONDS = 9
# The question arrives once the window has outlived that deadline.
_QUESTION_AFTER_SECONDS = _OPERATION_SECONDS + 2
# The code settles after the window ended, while nothing waits for it: it
# sleeps 10 seconds past the operation deadline.
_RUNS_ON = "import asyncio\nawait asyncio.sleep(19)\n'done'"
_LONGEST_WAIT = 600.0


def _set_operation_deadline(store_root: Path) -> None:
    config_path = instance_config_path(store_root)
    overlay = (
        yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if config_path.exists()
        else None
    ) or {}
    runtime = overlay.setdefault("runtime", {})
    runtime.setdefault("execution", {})["runtime_operation_timeout_seconds"] = (
        _OPERATION_SECONDS
    )
    config_path.write_text(yaml.safe_dump(overlay, sort_keys=True), encoding="utf-8")


async def test_a_message_ends_a_window_past_the_operation_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        code_tool_turn("Run the long job.", _RUNS_ON, wait=_LONGEST_WAIT),
        "The job runs on; the question is read next.",
        "It is still running.",
        "The job finished.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        _set_operation_deadline(tmp_path)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start the long job")
            server = host_server_state(host.app)
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.running),
                what="the waited CodeRun to run",
            )
            (claim,) = running.code_runs.running
            await anyio.sleep(_QUESTION_AFTER_SECONDS)
            question = await post_directed_message(host, context, "How far is it?")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: answered(snapshot, question),
                what="an answer to the question after the deadline passed",
            )
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and snapshot.code_runs.active_inference() is None
                and len(snapshot.code_runs.admissions) == 3,
                what="the code to settle and be read in the background",
            )
            (code,) = settled.code_runs.settled
            assert code.claim.claim_id == claim.claim_id
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            assert not code.claimed_inline
            phases = [
                admission.lifecycle.phase
                for admission in settled.code_runs.admissions
                if admission.lifecycle is not None
            ]
            assert phases == [InferencePhase.SUCCEEDED] * 3
