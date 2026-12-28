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
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_MARKER = "written-by-cancelled-code"
_WAIT = "import asyncio\nawait asyncio.sleep(3600)"


@pytest.mark.parametrize("grace", [None, 20], ids=["default", "extended"])
async def test_cleanup_uses_the_code_stop_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grace: int | None
) -> None:
    if grace is not None:
        (tmp_path / "config.yml").write_text(
            f"runtime:\n  execution:\n    compute_stop_grace_seconds: {grace}\n"
        )
    turns = (
        code_tool_turn(
            "Wait for cancellation.",
            """import asyncio
try:
    await me.dashboard.send("started")
    await asyncio.Event().wait()
finally:
    await asyncio.sleep(12)
    (me.agentdir / "cleaned").touch()""",
            background=True,
        ),
        "Waiting.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            root = context_shared_root(tmp_path, ContextId(context))
            await post_directed_message(host, context, "Start waiting")
            running = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(state.running_code)
                and any(
                    getattr(msg.content, "text", None) == "started"
                    for msg in state.messages
                ),
                what="the code to enter its wait",
            )
            (claim,) = running.running_code
            inference.enqueue_response(
                code_tool_turn("Cancel.", "None", cancel=(str(claim.code_run_id),))
            )
            inference.enqueue_response("Cancelled.")
            await post_directed_message(host, context, "Cancel the wait")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: any(
                    item.claim == claim for item in state.code_run_ends
                ),
                what="the cancelled code to settle",
            )
            assert (root / "cleaned").is_file() is (grace is not None)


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
                predicate=lambda state: len(state.running_code) == 2,
                what="both waits to run",
            )
            first, second = (
                running.running_code_run(claim.claim_id)
                for claim in running.running_code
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
                    for item in state.code_run_ends
                ),
                what="the chosen CodeRun to settle",
            )
            (cancelled,) = (
                item
                for item in settled.code_run_ends
                if item.claim.code_run_id == first.code_run_id
            )
            assert cancelled.outcome is CodeRunOutcome.CANCELLED, cancelled
            assert "model" in cancelled.detail, cancelled.detail
            assert any(
                claim.code_run_id == second.code_run_id
                for claim in settled.running_code
            ), settled.running_code


async def test_a_cancel_reaches_code_the_process_does_not_have_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancelled code ends at once and its process goes on.

    The code is never sent, even though the Host's work on it goes on right
    after the cancel.
    """

    arrived = anyio.Event()
    cancel_answered = anyio.Event()
    held: list[CodeRunClaim] = []
    open_process = ContextCodeRuntimeFactory.__call__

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
                    arrived.set()
                    with anyio.CancelScope(shield=True):
                        await cancel_answered.wait()
                return await run_code(runs, submission, claim, settle)

            async def cancel(runs: ExecuteCodeRun, claim: CodeRunClaim) -> bool:
                answer = await cancel_code(runs, claim)
                cancel_answered.set()
                return answer

            with monkeypatch.context() as patch:
                patch.setattr(type(execute), "__call__", run)
                patch.setattr(type(execute), "cancel", cancel)
                yield execute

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
                predicate=lambda state: len(state.code_run_ends) == 1,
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
                predicate=lambda state: len(state.code_run_ends) == 3,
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
                predicate=lambda state: len(state.code_run_ends) == 4,
                what="the last code to settle",
            )
    outcomes = {item.claim.claim_id: item for item in state.code_run_ends}
    cancelled = outcomes.pop(claim.claim_id)
    assert cancelled.outcome is CodeRunOutcome.CANCELLED, cancelled
    assert "model" in cancelled.detail, cancelled.detail
    # The last program ran in the process the cancelled code was meant for.
    assert [item.outcome for item in outcomes.values()] == [
        CodeRunOutcome.SUCCEEDED
    ] * 3, outcomes
    assert not list(tmp_path.rglob(_MARKER))
