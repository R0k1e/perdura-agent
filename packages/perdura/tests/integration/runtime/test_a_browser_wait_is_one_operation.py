"""One browser wait is one Operation, whichever way it ends."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("plugin.browser")]

_WAIT = "browser.page.wait_for_function"
_LONG_MS = 600_000


class _Agent:
    """The Agent of one workspace, asked to run code."""

    def __init__(self, host, inference: QueuedInferenceServer, context: str) -> None:
        self._host, self._inference, self.context = host, inference, context

    async def run(self, marker: str, code: str) -> tuple[CodeRunSettlement, dict]:
        before = len((await self._state(lambda _: True)).code_runs.settled)
        self._inference.answer_when(marker, execute_python_turn("Run it.", code))
        await post_directed_message(self._host, self.context, marker)
        state = await self._state(lambda now: len(now.code_runs.settled) > before)
        waits = {
            str(operation.operation_id): operation
            for operation in state.operations.operations
            if operation.request.name == _WAIT
        }
        return state.code_runs.settled[before], waits

    async def _state(self, predicate) -> ContextState:
        return await wait_for_context_state(
            host_server_state(self._host.app),
            context_id=self.context,
            predicate=predicate,
            what="the code of this request to end",
        )


@asynccontextmanager
async def _agent(
    root: Path, inference: QueuedInferenceServer, context: str | None = None
) -> AsyncIterator[_Agent]:
    async with open_lane_host(root) as host:
        yield _Agent(
            host, inference, context or await permitted_workspace_context(host)
        )


async def test_a_wait_ends_once_when_met_closed_or_left_by_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with _agent(tmp_path, inference) as agent:
            started, waits = await agent.run(
                "open-the-pages",
                f"""kept, closed = await browser.create(), await browser.create()
page, other = await kept.new_page(), await closed.new_page()
met = await page.wait_for_function("() => window.ready", timeout={_LONG_MS}).handle()
dropped = await other.wait_for_function("() => window.never", timeout={_LONG_MS}).handle()
left = await page.wait_for_function("() => window.never", timeout={_LONG_MS}).handle()
await page.evaluate("window.ready = 'yes'")
value = (await met)["value"]
await closed.close()
try:
    await dropped
    ended = "a value"
except OperationCancelled:
    ended = "cancelled"
(value, ended)""",
            )
            assert started.outcome is CodeRunOutcome.SUCCEEDED, started.traceback
            assert started.value_excerpt == "('yes', 'cancelled')"
            # Three calls, three rows: the wait has no Operation beside its call.
            met, dropped, left = waits.values()
            assert met.outcome is OperationOutcome.SUCCEEDED
            assert dropped.outcome is OperationOutcome.CANCELLED
            assert left.phase is OperationPhase.EXECUTING

        async with _agent(tmp_path, inference, agent.context) as agent:
            read, waits = await agent.run(
                "read-the-wait-left",
                """try:
    await left
    ended = "a value"
except OperationOutcomeUnknown:
    ended = "unknown"
((await met)["value"], ended)""",
            )
            assert read.outcome is CodeRunOutcome.SUCCEEDED, read.traceback
            assert read.value_excerpt == "('yes', 'unknown')"
            assert [wait.outcome for wait in waits.values()] == [
                OperationOutcome.SUCCEEDED,
                OperationOutcome.CANCELLED,
                OperationOutcome.OUTCOME_UNKNOWN,
            ]
