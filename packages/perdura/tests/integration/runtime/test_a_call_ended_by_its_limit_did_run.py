"""A call that ran and was ended by its own limit, or by a cancel, says that it ran.

A real Agent runs a command that writes a file and then outlasts its timeout,
sends a request that a server receives and never answers, and cancels a second
command. Then its process dies. The records of the calls, the failures the code
read, the settlement of the code, the next request to the model and the
Dashboard all say that each call may have taken effect.
"""

import json
import socket
import textwrap
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.recorded_run import run_and_record
from perdura.abi.execution.syscall import OperationOutcome, OperationOutcomeCertainty
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.context_tail import settlement_text

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_TIMED_OUT, _CANCELLED = OperationOutcome.TIMED_OUT, OperationOutcome.CANCELLED


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="A fixed program with the address of the test's own local server.",
)
def _program(url: str) -> str:
    return textwrap.dedent(
        f"""
        import asyncio, json, os, signal
        told = {{}}

        async def ends(name, handle):
            try:
                await handle
            except Exception as error:
                told[name] = [type(error).__name__, str(error)]

        def writes(name):
            return ["bash", "-c", f"echo acted > {{name}}.txt; sleep 60"]

        await ends("late", shell.spawn(writes("late"), timeout=2))
        await ends("sent", web.request("POST", {url!r}, json={{}}, timeout=2))
        gone = shell.spawn(writes("gone"))
        while not os.path.exists("gone.txt"):
            await asyncio.sleep(0.05)
        await gone.cancel()
        await ends("gone", gone)
        (me.workspace / "told.json").write_text(json.dumps(told))
        os.kill(os.getpid(), signal.SIGKILL)
        """
    )


async def test_every_reader_says_that_a_stopped_call_had_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as never_answers:
        url = f"http://127.0.0.1:{never_answers.getsockname()[1]}/orders"
        async with (
            scripted_inference(tmp_path, monkeypatch, ()) as inference,
            open_lane_host(tmp_path) as host,
        ):
            run = await run_and_record(
                host,
                inference,
                (code_tool_turn("Act.", _program(url)), "Done."),
                task="act and be stopped",
                consume_script=True,
            )
            (settled,) = run.state.code_run_ends
            page = await host.http.get(
                f"/ui-api/v1/contexts/{run.context_id}"
                f"/code-runs/{settled.claim.code_run_id}",
                headers=headers("read-code", "read-code"),
            )
    workspace = context_workspace_root(tmp_path, run.context_id)
    assert (workspace / "late.txt").read_text() == "acted\n"
    assert (workspace / "gone.txt").read_text() == "acted\n"

    expected = {
        ("shell.spawn", _TIMED_OUT),
        ("web.request", _TIMED_OUT),
        ("shell.spawn", _CANCELLED),
    }
    may_have_run = OperationOutcomeCertainty.MAY_HAVE_RUN
    recorded = [
        call
        for call in run.state.operations
        if call.outcome in {_TIMED_OUT, _CANCELLED}
    ]
    assert {(call.request.name, call.outcome) for call in recorded} == expected
    assert {call.certainty for call in recorded} == {may_have_run}

    told = json.loads((workspace / "told.json").read_text())
    assert {name: kind for name, (kind, _text) in told.items()} == {
        "late": "OperationTimedOut",
        "sent": "OperationTimedOut",
        "gone": "OperationCancelled",
    }
    for _kind, text in told.values():
        assert "taken effect" in text, text

    assert settled.outcome is CodeRunOutcome.INTERRUPTED
    assert {
        (call.name, call.outcome)
        for call in settled.operations
        if call.certainty is may_have_run
    } == expected
    assert settlement_text(settled).count("while it ran; it may have taken effect") == 3

    request = inference.received_payloads[-1]
    assert isinstance(request, dict)
    shown = json.loads(request["messages"][-1]["content"])["operations"]
    assert page.status_code == 200, page.text
    displayed = [
        effect
        for call in page.json()["code_run"]["operations"]
        for effect in call["effects"] or [call]
    ]
    for calls in (shown, displayed):
        assert {
            (call["name"], call["outcome"])
            for call in calls
            if call["certainty"] == may_have_run.value
        } == {(name, outcome.value) for name, outcome in expected}
