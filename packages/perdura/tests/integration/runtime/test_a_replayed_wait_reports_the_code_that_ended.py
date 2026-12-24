"""A replayed code call reports the CodeRun that ended while the Host stopped.

An inference waits on its code when the Host stops. The stop interrupts the
code. When the next start replays the inference, the call's result says the code
ended interrupted, never that it still runs in the background, and no other
inference is asked to read it.
"""

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_RUNS_ON = "import asyncio\nawait asyncio.Event().wait()"


def _code_results(payload: object) -> list[dict[str, object]]:
    """Every code tool result one provider request carries."""

    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    results: list[dict[str, object]] = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "tool":
            content = message.get("content")
            assert isinstance(content, str)
            body = json.loads(content)
            assert isinstance(body, dict)
            results.append(body)
    return results


async def test_a_replayed_wait_reports_its_interrupted_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    first = (code_tool_turn("Run the long job.", _RUNS_ON, wait=600.0),)
    async with scripted_inference(root, monkeypatch, first):
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start the long job")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.running)
                and state.code_runs.active_inference() is not None,
                what="the inference to wait on its running code",
            )
    replies = ("The job stopped with the Host.", "Never asked.")
    async with scripted_inference(root, monkeypatch, replies) as inference:
        async with open_lane_host(root) as host:
            await host_server_state(host.app).services.runtime.current(
                ContextId(context)
            )
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled)
                and state.code_runs.active_inference() is None
                and inference.request_count > 0,
                what="the replayed inference to end",
            )
            assert len(state.code_runs.admissions) == 1
            (settled,) = state.code_runs.settled
            assert settled.outcome is CodeRunOutcome.INTERRUPTED
            assert settled.claimed_inline and not settled.wakes
            (result,) = _code_results(inference.received_payloads[0])
            assert result["code_run_id"] == str(settled.claim.code_run_id)
            assert result["status"] == "ended: interrupted"
            assert result["detail"] == "The Host stopped while this CodeRun ran"
