"""A shell session ends with its workspace: a reclaim closes it, a reopen restores none.

One real Host on a temporary Instance, driven through the public plane. A
workspace opens a shell session and returns; Perdura reclaims it, and the
session its first execution left is no longer served when a message reopens
the workspace, while a session the reopened Agent opens itself works.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import permitted_personal_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.context import ContextGoalStatus, ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.handles")

_OPENS = execute_python_turn(
    "Open a session, use it once and finish.",
    "session = await shell.new_session()\n"
    'first = await session.spawn(["true"], timeout=30)\n'
    "await first.get()\n"
    'return "opened"',
)
_AFTER_REOPEN = execute_python_turn(
    "Use the old session, then open a new one.",
    """try:
    await session.spawn(["true"], timeout=30)
except Exception as gone:
    names = [kind.__name__ for kind in type(gone).__mro__]
    outcome = "refused" if "ResourceClosed" in names else "other"
else:
    outcome = "served"
fresh = await shell.new_session()
check = await fresh.spawn(["true"], timeout=30)
await check.get()
return outcome""",
)


def _closed(state: ContextState) -> bool:
    return state.record.lifecycle is ContextLifecycle.CLOSED


def _reclaimed_or_failed(state: ContextState) -> bool:
    return _closed(state) or any(run.phase is RunPhase.FAILED for run in state.runs)


def _returned(state: ContextState) -> str:
    outcome = state.record.goal_outcome
    assert outcome is not None and outcome.kind is ContextGoalStatus.RETURNED, outcome
    return outcome.excerpt or ""


async def _settled(host: LaneHost, context_id: str, runs: int, what: str):
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: len(state.runs) > runs and _reclaimed_or_failed(state),
        what=what,
    )


@pytest.mark.anyio
async def test_a_reclaimed_workspace_ends_its_shell_session_and_reopens_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, (_OPENS,)) as inference:
        async with open_lane_host(root) as host:
            await permitted_personal_context(host)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Keep a shell session",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("shell-session"),
            )
            assert isinstance(created, Success), created
            workspace_id = str(created.unwrap().context_id)
            first = await _settled(host, workspace_id, 0, "the workspace reclaimed")
            assert _closed(first), first.runs
            assert _returned(first) == "'opened'"

            inference.enqueue_response(_AFTER_REOPEN)
            await post_directed_message(host, workspace_id, "Use it again.")
            again = await _settled(
                host, workspace_id, len(first.runs), "the reopened workspace reclaimed"
            )

            assert _closed(again), again.runs
            assert again.runs[-1].error is None, again.runs[-1]
            assert _returned(again) == "'refused'"
