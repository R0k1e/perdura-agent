"""Archiving cancels native code and finishes its settlements before CLOSED."""

from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.code_run_definitions import CLAIM_CODE_RUN
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
    PublicWorkspaceRestoreRequest,
)
from perdura.sdk import ContextId as PublicContextId
from perdura.sdk import ContextLifecycle as PublicContextLifecycle
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


def _last_inference_succeeded(state: ContextState) -> bool:
    facts = inference_read_facts(state)
    return bool(facts) and facts[-1].phase is RunPhase.SUCCEEDED


async def _open_workspace(host: LaneHost) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Wait for the operator.",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey("close-native-code"),
    )
    assert isinstance(created, Success), created
    return created.unwrap().context_id


async def test_archive_lets_waiting_code_finish_its_cancellation_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Wait for archive.",
                "import asyncio\n"
                "try:\n"
                "    await me.dashboard.send('Waiting for archive.')\n"
                "    await asyncio.Event().wait()\n"
                "finally:\n"
                "    await asyncio.sleep(0)\n"
                "    print('Cancellation cleanup completed.')",
                background=True,
                notify="never",
            ),
            "Waiting.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            owner = await _open_workspace(host)
            server = host_server_state(host.app)
            running = await wait_for_context_state(
                server,
                context_id=str(owner),
                predicate=lambda state: bool(state.code_runs.running)
                and _last_inference_succeeded(state)
                and any(
                    getattr(message.content, "text", None) == "Waiting for archive."
                    for message in state.communication.all_messages()
                ),
                what="live code awaiting archive",
            )
            (claim,) = running.code_runs.running
            archived = await host.sdk.workspaces.archive(
                PublicContextId(owner),
                PublicWorkspaceArchiveRequest(
                    expected_revision=running.record.revision
                ),
                wait_for_archived=True,
                idempotency_key=IdempotencyKey("archive-waiting-code"),
            )
            assert archived.unwrap().lifecycle is PublicContextLifecycle.CLOSED
            closed = server.services.runtime.resident_state(ContextId(owner))
            assert closed.record.lifecycle is ContextLifecycle.CLOSED
            assert not closed.code_runs.pending
            assert not closed.code_runs.running
            (settlement,) = closed.code_runs.settled
            assert settlement.claim == claim
            assert settlement.outcome is CodeRunOutcome.CANCELLED
            assert "Cancellation cleanup completed." in settlement.stdout_tail


async def test_archive_settles_code_that_has_not_claimed_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    claim_entered, release_claim = anyio.Event(), anyio.Event()
    submit = ContextSupervisor.submit

    async def hold_claim(
        self: ContextSupervisor,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if command.name == CLAIM_CODE_RUN and not claim_entered.is_set():
            claim_entered.set()
            await release_claim.wait()
        return await submit(self, context_id, command, deadline=deadline)

    monkeypatch.setattr(ContextSupervisor, "submit", hold_claim)
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Send a report.",
                "await me.dashboard.send('This code must never execute.')",
                background=True,
                notify="never",
            ),
            "The report is queued.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            owner = await _open_workspace(host)
            server = host_server_state(host.app)
            try:
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await claim_entered.wait()
                queued = await wait_for_context_state(
                    server,
                    context_id=str(owner),
                    predicate=lambda state: bool(state.code_runs.unclaimed())
                    and _last_inference_succeeded(state),
                    what="the submitted code before its claim commits",
                )
                (submission,) = queued.code_runs.unclaimed()
                archived = await host.sdk.workspaces.archive(
                    PublicContextId(owner),
                    PublicWorkspaceArchiveRequest(
                        expected_revision=queued.record.revision
                    ),
                    idempotency_key=IdempotencyKey("archive-before-claim"),
                )
                assert archived.unwrap().lifecycle is PublicContextLifecycle.CLOSING
            finally:
                release_claim.set()
            closed = await wait_for_context_state(
                server,
                context_id=str(owner),
                predicate=lambda state: state.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the Context to close after queued code settles",
            )
            assert not closed.code_runs.pending
            assert not closed.code_runs.running
            (settlement,) = closed.code_runs.settled
            assert settlement.claim.code_run_id == submission.code_run_id
            assert settlement.outcome is CodeRunOutcome.CANCELLED
            assert not settlement.operations
            history = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/history/messages", params={"limit": 200}
            )
            assert history.status_code == 200, history.text
            facts = history.json()
            assert facts["next_after_position"] is None
            (cancellation,) = [
                row["data"]
                for row in facts["records"]
                if row["message_name"] == "code_run.cancel_requested"
            ]
            assert cancellation["code_run_id"] == str(submission.code_run_id)

            reopened = await host.sdk.workspaces.restore(
                PublicContextId(owner),
                PublicWorkspaceRestoreRequest(expected_revision=closed.record.revision),
                idempotency_key=IdempotencyKey("restore-with-no-queued-code"),
            )
            assert reopened.unwrap().lifecycle is PublicContextLifecycle.OPEN
            after = server.services.runtime.resident_state(ContextId(owner))
            assert not after.code_runs.pending
            assert not after.code_runs.running
            assert after.code_runs.settled == closed.code_runs.settled
            assert not any(
                getattr(message.content, "text", None)
                == "This code must never execute."
                for message in after.communication.all_messages()
            )
