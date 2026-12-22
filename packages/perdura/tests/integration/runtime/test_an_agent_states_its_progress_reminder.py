"""An Agent states its own default first reminder for a CodeRun that runs long.

Code on a real Host configures `progress_reminder`; the code the Agent submits
afterwards carries that first interval unless its `code` call states one.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.kernel.context.code_run_state import DEFAULT_PROGRESS_REMINDER_SECONDS

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_CONFIGURE = (
    "from perdura.abi.execution.context import ExecutionContextSettingsPatch\n"
    "await workspace.settings.configure(\n"
    "    ExecutionContextSettingsPatch(progress_reminder=120.0),\n"
    "    reason='Remind me sooner',\n"
    ")\n"
    "True"
)


_WAIT = "import asyncio\nawait asyncio.sleep(3600)"


async def _reminder_while_running(host: LaneHost, context: str) -> float | None:
    """The first reminder of the CodeRun that runs now, read from its submission."""

    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda current: any(
            current.code_runs.running_submission(claim.claim_id) is not None
            for claim in current.code_runs.running
        ),
        what="the CodeRun to run",
    )
    (claim,) = state.code_runs.running
    submission = state.code_runs.running_submission(claim.claim_id)
    assert submission is not None
    return submission.progress_reminder_seconds


async def _settled(host: LaneHost, context: str) -> None:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda current: bool(current.code_runs.settled)
        and not current.code_runs.pending,
        what="the setting's CodeRun to settle",
    )


async def test_code_after_the_setting_carries_the_agents_reminder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (
        code_tool_turn("Set it.", _CONFIGURE),
        "Set.",
        code_tool_turn("Wait.", _WAIT, background=True),
        "Waiting.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Set it")
            await _settled(host, context)
            await post_directed_message(host, context, "Wait")
            assert await _reminder_while_running(host, context) == 120.0


async def test_a_code_call_that_states_none_takes_the_runtimes_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    turns = (code_tool_turn("Wait.", _WAIT, background=True), "Waiting.")
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Wait")
            reminder = await _reminder_while_running(host, context)
    assert reminder == DEFAULT_PROGRESS_REMINDER_SECONDS
