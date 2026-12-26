"""An inference that answers a person knows what to do with open work and accounts."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference

pytestmark = pytest.mark.anyio


def _module_text(prompt: str, module: str) -> str:
    """The catalog's line that says what one module is for."""

    (line,) = (
        line for line in prompt.splitlines() if line.startswith(f"module {module}:")
    )
    return line


async def test_a_person_writing_beside_open_work_is_answered_with_both_hints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    responses = (
        execute_python_turn(
            "Open work and read the accounts.",
            "item = await work.create('Draft the vendor letter')\n"
            "await comms.list_configured()",
        ),
        "The letter is open.",
        "Noted.",
    )
    async with scripted_inference(store_root, monkeypatch, ()) as inference:
        # The Agent is reminded later of the letter it leaves open.
        inference.answer_when("work.idle_reminded", "It stays open.")
        async with open_lane_host(store_root) as host:
            context_id = await permitted_workspace_context(host)
            for response in responses:
                inference.enqueue_response(response)
            await converse(host, context_id, "Write to the vendor.")
            await converse(host, context_id, "Do not write to them any more.")
            payloads = list(inference.received_payloads)

    prompt = "\n".join(
        message["content"]
        for message in payloads[-1]["messages"]
        if isinstance(message["content"], str)
    )
    assert "Do not write to them any more." in prompt
    assert "Draft the vendor letter" in prompt
    work = _module_text(prompt, "work")
    assert "person" in work and "update" in work and "cancel" in work
    # The code read an empty list; the same prompt says what empty means and
    # names a call that the catalog has.
    assert '"value": "[]"' in payloads[1]["messages"][-1]["content"]
    comms = _module_text(prompt, "comms")
    assert "comms.list_configured()" in comms and "setup.begin" in comms
    assert "module comms.telegram.setup:" in prompt
