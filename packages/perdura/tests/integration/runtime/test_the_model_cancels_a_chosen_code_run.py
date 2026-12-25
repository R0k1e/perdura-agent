"""The model cancels one CodeRun it chooses; the others keep running.

On a real Host two background CodeRuns wait. A later message's inference
names one of them in its `code` call's `cancel`; that CodeRun settles
cancelled with the model as its cause, and the other keeps running.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.coderun.code_residency import ContextCodeRuntimeFactory
from perdura.infra.inbox.scheduler import ExecuteCodeRun, SettleCodeRunCallback
from perdura.infra.runtime.sandbox.code_run_protocol import CODE_RUN_START
from perdura.infra.runtime.sandbox.sandbox_channel import (
    ChannelMessage,
    SandboxChannel,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_MARKER = "written-by-cancelled-code"
_WAIT = "import asyncio\nawait asyncio.sleep(3600)"


async def test_the_model_cancels_the_code_run_it_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        code_tool_turn("Start the first wait.", _WAIT, background=True),
        code_tool_turn("Start the second wait.", _WAIT, background=True),
        "Both waits run.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start two waits")
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.running) == 2,
                what="both waits to run",
            )
            first, second = (
                running.code_runs.running_submission(claim.claim_id)
                for claim in running.code_runs.running
            )
            assert first is not None and second is not None
            chosen = str(first.code_run_id)
            inference.enqueue_response(
                code_tool_turn(
                    "Stop the first wait.",
                    return_expression("'stopping'"),
                    cancel=(chosen,),
                )
            )
            # The cancelled CodeRun's result is a new input of its own.
            inference.enqueue_response("The first wait is stopped.")
            await post_directed_message(host, context, "Stop the first wait")
            settled = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: any(
                    item.claim.code_run_id == first.code_run_id
                    for item in state.code_runs.settled
                ),
                what="the chosen CodeRun to settle",
            )
            (cancelled,) = (
                item
                for item in settled.code_runs.settled
                if item.claim.code_run_id == first.code_run_id
            )
            assert cancelled.outcome is CodeRunOutcome.CANCELLED, cancelled
            assert "model" in cancelled.detail, cancelled.detail
            assert any(
                claim.code_run_id == second.code_run_id
                for claim in settled.code_runs.running
            ), settled.code_runs.running


@pytest.mark.parametrize("cancelled_when", ["before the send", "during the send"])
async def test_a_cancel_reaches_code_the_process_does_not_have_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancelled_when: str
) -> None:
    """The cancelled code ends at once and its process goes on.

    Cancelled before it was sent, the code is never sent, even though the
    Host's work on it goes on right after the cancel.
    """

    arrived = anyio.Event()
    cancelling = anyio.Event()
    cancel_answered = anyio.Event()
    held: list[CodeRunClaim] = []
    open_process = ContextCodeRuntimeFactory.__call__
    send = SandboxChannel.send

    async def hold_the_send(self: SandboxChannel, msg: ChannelMessage) -> None:
        if (
            cancelled_when == "during the send"
            and msg.get("type") == CODE_RUN_START
            and _MARKER in str(msg["code"])
        ):
            arrived.set()
            await cancelling.wait()
        await send(self, msg)

    @asynccontextmanager
    async def open_held_process(
        self: ContextCodeRuntimeFactory,
        first_submission: CodeRunSubmission,
        *,
        file_policy: CurrentFilePolicy,
    ) -> AsyncIterator[ExecuteCodeRun]:
        async with open_process(
            self, first_submission, file_policy=file_policy
        ) as execute:
            run_code, cancel_code = type(execute).__call__, type(execute).cancel

            async def run(
                runs: ExecuteCodeRun,
                submission: CodeRunSubmission,
                claim: CodeRunClaim,
                settle: SettleCodeRunCallback,
            ) -> CodeRunSettlement:
                if _MARKER in submission.canonical_code:
                    held.append(claim)
                    if cancelled_when == "before the send":
                        arrived.set()
                        with anyio.CancelScope(shield=True):
                            await cancel_answered.wait()
                return await run_code(runs, submission, claim, settle)

            async def cancel(runs: ExecuteCodeRun, claim: CodeRunClaim) -> bool:
                cancelling.set()
                answer = await cancel_code(runs, claim)
                cancel_answered.set()
                return answer

            with monkeypatch.context() as patch:
                patch.setattr(type(execute), "__call__", run)
                patch.setattr(type(execute), "cancel", cancel)
                yield execute

    monkeypatch.setattr(SandboxChannel, "send", hold_the_send)
    monkeypatch.setattr(ContextCodeRuntimeFactory, "__call__", open_held_process)
    turns = (
        code_tool_turn("Note the process.", "import os\nprocess = os.getpid()"),
        code_tool_turn(
            "Write a file, then wait.",
            f'open("{_MARKER}", "w").close()\n{_WAIT}',
            background=True,
        ),
        "It runs.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Start")
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await arrived.wait()
            (claim,) = held
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 1,
                what="the first code to settle",
            )
            inference.enqueue_response(
                code_tool_turn("Stop it.", "None", cancel=(str(claim.code_run_id),))
            )
            inference.enqueue_response("It is stopped.")
            await post_directed_message(host, context, "Stop it")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 3,
                what="the cancelled code to settle",
            )
            inference.enqueue_response(
                code_tool_turn(
                    "Compare the process.",
                    "import os\nassert process == os.getpid()",
                )
            )
            inference.enqueue_response("Done.")
            await post_directed_message(host, context, "Compare")
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 4,
                what="the last code to settle",
            )
    outcomes = {item.claim.claim_id: item for item in state.code_runs.settled}
    cancelled = outcomes.pop(claim.claim_id)
    assert cancelled.outcome is CodeRunOutcome.CANCELLED, cancelled
    assert "model" in cancelled.detail, cancelled.detail
    # The last program ran in the process the cancelled code was meant for.
    assert [item.outcome for item in outcomes.values()] == [
        CodeRunOutcome.SUCCEEDED
    ] * 3, outcomes
    if cancelled_when == "before the send":
        assert not cancelled.started
        assert not list(tmp_path.rglob(_MARKER))
    else:
        assert cancelled.started
