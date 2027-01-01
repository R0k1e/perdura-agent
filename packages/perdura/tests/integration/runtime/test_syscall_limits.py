"""An Instance overlay meters calls even when code submits them together."""

from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.recorded_run import run_and_record
from perdura.infra.config.paths import instance_config_path


@pytest.mark.anyio
@pytest.mark.parametrize("limit", ["rate: 1, window_secs: 8", "max_concurrent: 1"])
async def test_a_second_command_waits_for_its_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    instance_config_path(tmp_path).write_text(
        f"runtime:\n  syscall_limits:\n    shell.spawn: {{{limit}}}\n"
    )
    program = """
import asyncio
session = await shell.new_session()
first = session.spawn(["bash", "-c", "touch first; sleep 5"])
while not (me.workspace / "first").exists():
    await asyncio.sleep(0.05)
second = shell.spawn(["true"])
await first
await second
"""
    async with (
        scripted_inference(tmp_path, monkeypatch, ()) as inference,
        open_lane_host(tmp_path) as host,
    ):
        run = await run_and_record(
            host,
            inference,
            (code_tool_turn("Run commands", program), "Done."),
            task="Run commands",
            consume_script=True,
        )
    first, second = [
        call for call in run.state.operations if call.request.name == "shell.spawn"
    ]
    assert first.terminal_at is not None
    assert second.requested_at < first.terminal_at
    assert second.started_at is not None
    assert second.started_at >= first.terminal_at
    if limit.startswith("rate"):
        assert second.started_at - first.started_at >= 8
