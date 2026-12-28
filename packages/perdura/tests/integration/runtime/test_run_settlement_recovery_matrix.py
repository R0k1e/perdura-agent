"""Public cancellation, failure, recovery and Handles around native CodeRuns.

Each test drives a real Host through its public boundary and reads the
CodeRun settlements and inferences it committed. A process mark in the
sandbox's environment tells whether later code ran in the same process.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    NATIVE_REPORT_RETURN_MARKER,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.recorded_run import run_and_record
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey, PublicContextControlRequest
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

_OPERATOR_CANCELLED = "The operator cancelled this CodeRun"
_PROCESS_MARK = "PERDURA_TEST_FIRST_PROCESS"
_MARK_THE_PROCESS = f"import os\nos.environ[{_PROCESS_MARK!r}] = '1'\n"
_SAME_PROCESS = execute_python_turn(
    "Checking whether the earlier process still runs this code.",
    f"import os\nos.environ.get({_PROCESS_MARK!r}) == '1'"
    f"  # {NATIVE_REPORT_RETURN_MARKER}",
)

_STARTED_FILE = "cancel-target-started"
# Written without an await right before the part the cancel must reach, so a
# cancel sent after the file exists cannot land on an earlier line.
_MARK_STARTED = (
    "from pathlib import Path\n"
    f"(Path(me.agentdir) / {_STARTED_FILE!r}).write_text('started')\n"
)
# The loop never awaits, so the CancelledError a graceful cancel raises in its
# task never reaches it.
_UNRESPONSIVE_CODE = execute_python_turn(
    "Keeping the sandbox busy until cancellation escalates.",
    f"""{_MARK_THE_PROCESS}{_MARK_STARTED}while True:
    pass""",
)

# Graceful cancellation reaches this code, which then ends its own process.
_DIES_WHEN_CANCELLED = execute_python_turn(
    "Waiting until cancelled, then ending this sandbox process.",
    f"""{_MARK_THE_PROCESS}import asyncio, signal
{_MARK_STARTED}try:
    await asyncio.Event().wait()
except asyncio.CancelledError:
    os.kill(os.getpid(), signal.SIGKILL)""",
)

_REPEATED_AGENT_FAILURE = execute_python_turn(
    "Repeating the same Agent error.",
    'raise ValueError("the same ordinary failure")',
)
_ANSWERED_THE_CANCEL = "The operator cancelled that code, so I stopped."
_STOPPED_REPEATING = "The same failure repeats, so I stopped."
_AGENT_CODE_FAILURE = execute_python_turn(
    "Recovering from an Agent error.",
    f"""{_MARK_THE_PROCESS}raise ValueError("this is an Agent failure, not a runtime loss")""",
)

_BIND_REQUEST = "Bind a reply Handle before the sandbox dies."
_KILL_REQUEST = "End the sandbox that holds the reply Handle."
_REPLY_AFTER_SANDBOX_DEATH = "Reply sent from the restored namespace."
_HOLD_REPLY_HANDLE = execute_python_turn(
    "Holding the inbound reply Handle.",
    f"""{_MARK_THE_PROCESS}page = await me.dashboard.messages(limit=10)
request = next(row for row in page["messages"]
               if row["data"].get("text") == {_BIND_REQUEST!r})
held_reply_handle = me.get(request["message_id"])
None  # {NATIVE_REPORT_RETURN_MARKER}""",
)
_KILL_SANDBOX = execute_python_turn(
    "Ending this sandbox process.",
    """import os, signal
os.kill(os.getpid(), signal.SIGKILL)""",
)
_REPLY_FROM_THE_RESTORED_HANDLE = execute_python_turn(
    "Replying with the Handle restored from the committed namespace.",
    f"""import os
receipt = await held_reply_handle.reply({_REPLY_AFTER_SANDBOX_DEATH!r})
os.environ.get({_PROCESS_MARK!r}) == '1'  # {NATIVE_REPORT_RETURN_MARKER}""",
)


@dataclass(frozen=True)
class _Conversation:
    """The personal Context of one Host and the scripted model answering it."""

    host: LaneHost
    inference: QueuedInferenceServer
    context_id: str

    async def wait(
        self, predicate: Callable[[ContextView], bool], what: str
    ) -> ContextView:
        return await wait_for_context_state(
            host_server_state(self.host.app),
            context_id=self.context_id,
            predicate=predicate,
            what=what,
        )

    async def settled(self, count: int) -> ContextView:
        """The state once `count` CodeRuns settled and no inference works."""

        return await self.wait(
            lambda state: len(state.code_run_ends) >= count
            and state.active_inference is None
            and not state.open_code_runs
            and not state.running_code,
            f"CodeRun {count} to settle and its inference to end",
        )

    async def cancel(self, key: str) -> None:
        state = await self.wait(lambda _: True, "the current control revision")
        cancelled = await self.host.sdk.contexts.cancel(
            SdkContextId(self.context_id),
            PublicContextControlRequest(
                expected_revision=state.record.control_revision
            ),
            idempotency_key=IdempotencyKey(key),
        )
        assert isinstance(cancelled, Success), cancelled


@asynccontextmanager
async def _conversation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: tuple[ScriptedTurn, ...]
) -> AsyncIterator[_Conversation]:
    async with scripted_inference(tmp_path, monkeypatch, script) as inference:
        async with open_lane_host(tmp_path) as host:
            yield _Conversation(host, inference, await personal_context_id(host))


def _inference_phases(state: ContextView) -> list[RunPhase]:
    return [fact.phase for fact in state.inference_facts]


def _assert_rechecked_in_a_new_process(settlement: CodeRunSettlement) -> None:
    assert settlement.outcome is CodeRunOutcome.SUCCEEDED, settlement.traceback
    assert settlement.value_excerpt == "False", settlement


@dataclass(frozen=True)
class _CancelledThenRechecked:
    stopped: CodeRunSettlement
    # The Provider request of the inference the cancelled settlement woke.
    woken_request: str
    checked: ContextView


async def _cancel_then_recheck(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: ScriptedTurn,
) -> _CancelledThenRechecked:
    """Run `code` until it marks its start, cancel it, then run code again.

    A settlement the cancelled inference no longer awaits wakes the model as a
    background CodeRun's would, so the script answers that wake with a reply.
    """

    async with _conversation(
        tmp_path, monkeypatch, (_ANSWERED_THE_CANCEL,)
    ) as conversation:
        conversation.inference.answer_when("start-the-code", code)
        await post_directed_message(
            conversation.host, conversation.context_id, "start-the-code"
        )
        started = (
            context_shared_root(tmp_path, ContextId(conversation.context_id))
            / _STARTED_FILE
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while not started.is_file():
                await anyio.sleep(0.02)
        await conversation.cancel("cancel:the-running-code")
        cancelled = await conversation.wait(
            lambda state: parked(state)
            and _inference_phases(state) == [RunPhase.CANCELLED, RunPhase.SUCCEEDED],
            "the cancelled inference and the one its settlement woke to end",
        )
        (stopped,) = cancelled.code_run_ends
        conversation.inference.answer_when("check-the-process", _SAME_PROCESS)
        await post_directed_message(
            conversation.host, conversation.context_id, "check-the-process"
        )
        checked = await conversation.settled(2)
    inference = conversation.inference
    assert inference.exhausted_requests == 0, inference.refused_observations
    # The code, the reply to the wake, the check and the reply to its result.
    assert inference.request_count == 4
    assert _inference_phases(checked) == [
        RunPhase.CANCELLED,
        RunPhase.SUCCEEDED,
        RunPhase.SUCCEEDED,
    ]
    return _CancelledThenRechecked(
        stopped=stopped,
        woken_request=json.dumps(inference.received_payloads[1]),
        checked=checked,
    )


async def test_public_cancel_escalates_for_unresponsive_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _cancel_then_recheck(tmp_path, monkeypatch, _UNRESPONSIVE_CODE)

    assert observed.stopped.outcome is CodeRunOutcome.CANCELLED, observed.stopped
    assert observed.stopped.detail == _OPERATOR_CANCELLED
    assert _OPERATOR_CANCELLED in observed.woken_request
    # The busy process was abandoned and closed, not left serving code.
    _assert_rechecked_in_a_new_process(observed.checked.code_run_ends[1])


async def test_graceful_cancel_prevents_recovery_after_sandbox_death(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = await _cancel_then_recheck(tmp_path, monkeypatch, _DIES_WHEN_CANCELLED)

    # The sandbox died while cancelling: the CodeRun stays cancelled rather
    # than interrupted, and the model is told of the cancel, not of a death.
    assert observed.stopped.outcome is CodeRunOutcome.CANCELLED, observed.stopped
    assert observed.stopped.detail == _OPERATOR_CANCELLED
    assert _OPERATOR_CANCELLED in observed.woken_request
    code_run_id = observed.stopped.claim.code_run_id
    assert f"{code_run_id} cancelled" in observed.woken_request
    assert f"{code_run_id} interrupted" not in observed.woken_request
    _assert_rechecked_in_a_new_process(observed.checked.code_run_ends[1])


async def test_repeated_loss_of_the_process_bounds_code_and_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_runtime_overlay(tmp_path, {"execution": {"max_system_recovery_restarts": 0}})
    run = await run_and_record(
        tmp_path,
        monkeypatch,
        (*(_KILL_SANDBOX,) * 6, _STOPPED_REPEATING),
        task="Repeat the process loss",
    )
    assert [item.outcome for item in run.state.code_run_ends] == [
        CodeRunOutcome.INTERRUPTED
    ] * 6
    assert run.state.code_run_ends[-1].progress_limited
    assert run.inference.request_count == 7
    assert not run.inference.received_payloads[-1].get("tools")
    assert run.inference.exhausted_requests == 0


async def test_repeated_background_process_loss_stops_waking_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_runtime_overlay(
        tmp_path, {"execution": {"max_code_runs_without_progress": 2}}
    )
    turn = code_tool_turn("End the process", _KILL_SANDBOX.code, background=True)
    run = await run_and_record(
        tmp_path,
        monkeypatch,
        (turn, "Waiting.") * 3,
        task="Repeat the background process loss",
        consume_script=True,
    )
    assert run.inference.request_count == 6
    assert run.inference.exhausted_requests == 0
    assert len(run.state.code_run_ends) == 3
    assert run.state.code_run_ends[-1].progress_limited


async def test_code_uses_its_configured_no_progress_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "custom-agent-failure-ceiling"
    write_runtime_overlay(
        store_root, {"execution": {"max_code_runs_without_progress": 2}}
    )
    run = await run_and_record(
        store_root,
        monkeypatch,
        # The first failure is a new observation; the next two are not, and
        # the second of them reaches the limit, which leaves only a reply.
        (*(_REPEATED_AGENT_FAILURE,) * 3, _STOPPED_REPEATING),
        task="stop after the configured number of repeated Agent failures",
    )

    settled = run.state.code_run_ends
    assert [item.outcome for item in settled] == [CodeRunOutcome.FAILED] * 3
    assert [
        None if item.progress is None else item.progress.streak for item in settled
    ] == [0, 1, 2], settled
    assert [item.progress_limited for item in settled] == [False, False, True]
    assert run.inference.request_count == 4
    assert all(
        run.inference.received_payloads[index].get("tools") for index in range(3)
    )
    assert not run.inference.received_payloads[-1].get("tools")
    assert run.inference.exhausted_requests == 0, run.inference.refused_observations
    assert _inference_phases(run.state) == [RunPhase.SUCCEEDED]


async def test_agent_code_failure_continues_without_system_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = await run_and_record(
        tmp_path / "agent-failure-with-recovery-enabled",
        monkeypatch,
        (_AGENT_CODE_FAILURE, _SAME_PROCESS),
        task="continue after an ordinary Agent code failure",
    )

    failed, continued = run.state.code_run_ends
    assert run.result.status is RunOutcomeStatus.RETURNED, run.result.error
    assert failed.outcome is CodeRunOutcome.FAILED, failed
    assert failed.exception_type == "ValueError", failed
    # The same inference went on, in the process the failed code left running.
    assert continued.outcome is CodeRunOutcome.SUCCEEDED, continued.traceback
    assert continued.value_excerpt == "True", continued
    assert _inference_phases(run.state) == [RunPhase.SUCCEEDED]
    assert run.inference.exhausted_requests == 0, run.inference.refused_observations


async def test_reply_handle_survives_sandbox_death_and_replies_after_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (_HOLD_REPLY_HANDLE, _KILL_SANDBOX, _REPLY_FROM_THE_RESTORED_HANDLE)
    async with _conversation(tmp_path, monkeypatch, script) as conversation:
        inbound = await post_directed_message(
            conversation.host, conversation.context_id, _BIND_REQUEST
        )
        await conversation.settled(1)
        await post_directed_message(
            conversation.host, conversation.context_id, _KILL_REQUEST
        )
        state = await conversation.settled(3)

    held, killed, replied = state.code_run_ends
    assert held.outcome is CodeRunOutcome.SUCCEEDED, held.traceback
    assert killed.outcome is CodeRunOutcome.INTERRUPTED, killed
    # The Handle came back from the committed namespace in a new process.
    _assert_rechecked_in_a_new_process(replied)
    assert _inference_phases(state) == [RunPhase.SUCCEEDED, RunPhase.SUCCEEDED]
    assert conversation.inference.exhausted_requests == 0, (
        conversation.inference.refused_observations
    )
    endpoint = context_endpoint_id(ContextId(conversation.context_id))
    replies = [
        message
        for message in state.messages
        if message.sender_endpoint_id == endpoint
        and getattr(message.content, "text", None) == _REPLY_AFTER_SANDBOX_DEATH
    ]
    assert len(replies) == 1, replies
    assert str(replies[0].reply_to) == inbound
