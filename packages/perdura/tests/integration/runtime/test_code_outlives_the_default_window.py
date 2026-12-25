"""Code whose call states no wait runs on after the product's own window.

On a real Host one program waits for a file that the test writes. The call says
nothing of how long it waits, so its inference goes on after the default window,
is told that the code runs on, and is asked once more when the code ends.
"""

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.app.code_run_submission import DEFAULT_CODE_WAIT_SECONDS
from perdura.kernel.context.code_run_state import CodeRunOutcome

pytestmark = pytest.mark.anyio


async def test_code_runs_on_after_the_window_its_call_did_not_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    release = tmp_path / "release"
    program = (
        "import asyncio\nfrom pathlib import Path\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    await asyncio.sleep(0.05)\n"
        "'released'"
    )
    turns = (
        code_tool_turn("Wait for the file.", program, default_window=True),
        "It runs on.",
        "It ended.",
    )
    async with (
        scripted_inference(root, monkeypatch, turns) as inference,
        open_lane_host(root) as host,
    ):
        server = host_server_state(host.app)
        context = await personal_context_id(host)
        question = await post_directed_message(host, context, "Wait for the file")
        running = await wait_for_context_state(
            server,
            context_id=context,
            predicate=lambda view: answered(view, question),
            what="the answer beside the code",
        )
        assert len(running.running_code) == 1
        assert not running.code_run_ends
        asked, told = inference.received_request_times
        assert told - asked >= DEFAULT_CODE_WAIT_SECONDS
        assert "running in the background" in json.dumps(inference.received_payloads[1])

        release.touch()
        ended = await wait_for_context_state(
            server,
            context_id=context,
            predicate=lambda view: bool(view.code_run_ends) and parked(view),
            what="the end of the code and its answer",
        )
        (settled,) = ended.code_run_ends
        assert settled.outcome is CodeRunOutcome.SUCCEEDED, settled.detail
        assert settled.value_excerpt == "'released'"
        assert inference.request_count == 3
        assert str(settled.claim.code_run_id) in json.dumps(
            inference.received_payloads[2]
        )
