"""A reminder that code still runs is over once that code has ended.

The reminder arrives while the Agent is busy, and the code ends before the Agent
reads it. The Agent then never reads that the code still runs.
"""

import threading
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    input_text,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.context.code_run_state import CODE_RUN_STILL_RUNNING

pytestmark = pytest.mark.anyio

_BUSY = "Keep busy"
_REMIND_SOON = (
    "from perdura.abi.execution.context import ExecutionContextSettingsPatch\n"
    "await workspace.settings.configure(\n"
    "    ExecutionContextSettingsPatch(progress_reminder=1.0),\n"
    "    reason='Remind me soon',\n"
    ")\n"
    "True"
)


class _BusyModel(QueuedInferenceServer):
    """A model that answers one message only when it is told to."""

    def __init__(self, turns: tuple[ScriptedTurn, ...]) -> None:
        super().__init__(turns)
        self.go_on = threading.Event()

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if _BUSY in input_text(request.payload):
            self.go_on.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return super()._answer_outside_the_script(request)


async def test_an_agent_reads_no_reminder_of_code_that_has_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    let_it_end = tmp_path / "end"
    waits = (
        "import asyncio, pathlib\n"
        f"while not pathlib.Path({str(let_it_end)!r}).exists():\n"
        "    await asyncio.sleep(0.05)"
    )
    inference = _BusyModel(
        (
            code_tool_turn("Set it.", _REMIND_SOON),
            "Set.",
            code_tool_turn("Wait.", waits, background=True, notify="never"),
            "It runs.",
            "I was busy.",
            "Nothing runs.",
            "Nothing more.",
        )
    )
    root = tmp_path / "instance"
    with inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        async with open_lane_host(root) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)

            async def until(holds, what: str):
                return await wait_for_context_state(
                    server, context_id=context, predicate=holds, what=what
                )

            try:
                asked = await post_directed_message(host, context, "Set it")
                await until(lambda state: answered(state, asked), "the setting")
                await post_directed_message(host, context, "Wait")
                await until(lambda state: bool(state.running_code), "the code to run")
                busy = await post_directed_message(host, context, _BUSY)
                await until(
                    lambda state: any(
                        item.name == CODE_RUN_STILL_RUNNING and item.unowned
                        for item in state.inputs
                    )
                    and any(
                        ran.communication_origin is not None
                        and str(ran.communication_origin.message_id) == busy
                        for ran in state.inferences
                    ),
                    "a reminder to wait beside the busy Agent",
                )
                await anyio.Path(let_it_end).touch()
                await until(lambda state: not state.running_code, "the code to end")
            finally:
                inference.go_on.set()
            await until(lambda state: answered(state, busy), "the busy Agent to end")
            before = len(inference.received_payloads)
            asked = await post_directed_message(host, context, "Does anything run?")
            await until(lambda state: answered(state, asked), "the answer")
            read = [str(payload) for payload in inference.received_payloads[before:]]
            assert read
            assert not [text for text in read if str(CODE_RUN_STILL_RUNNING) in text]
