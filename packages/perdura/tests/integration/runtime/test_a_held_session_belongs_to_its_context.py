"""A shell session ends with its Agent: a reclaim closes it, a reopen restores none.

One real Host on a temporary Instance, driven through the public plane. A
workspace hands the work to a helper Agent, which opens a shell session and
returns; Perdura reclaims the idle helper, and the session its first execution
left is no longer served when a message reopens it, while a session the
reopened helper opens itself works.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import permitted_personal_context, post_directed_message
from helpers.host_context_observation import PARK_PROGRAM, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.handles")

_HAND_OFF = execute_python_turn(
    "Hand the shell work to a helper.",
    'helper = await agents.create("Keep a shell session.")\n' + PARK_PROGRAM,
)
_OPENS = execute_python_turn(
    "Open a session, use it once and finish.",
    "session = await shell.new_session()\n"
    'first = session.spawn(["true"], timeout=30)\n'
    "await first\n" + return_expression('"opened"'),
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
check = fresh.spawn(["true"], timeout=30)
await check
"""
    + return_expression("outcome"),
)


def _closed(state: ContextState) -> bool:
    return state.record.lifecycle is ContextLifecycle.CLOSED


def _reclaimed_or_failed(state: ContextState) -> bool:
    return _closed(state) or any(
        fact.phase is RunPhase.FAILED for fact in inference_read_facts(state)
    )


def _ended(state: ContextState) -> int:
    """How many inferences of the Context have ended."""
    return sum(
        item.lifecycle is not None and item.lifecycle.phase is not InferencePhase.QUEUED
        for item in state.code_runs.admissions
    )


def _returned(state: ContextState) -> object:
    outcome = run_outcome(state)
    assert outcome.status is RunOutcomeStatus.RETURNED, outcome
    return outcome.output


async def _settled(host: LaneHost, context_id: str, ended: int, what: str):
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: _ended(state) > ended and _reclaimed_or_failed(state),
        what=what,
    )


async def _helper(host: LaneHost, parent_id: str) -> str:
    """The one child Agent of `parent_id`, once it is provisioned."""

    def ready() -> list[str]:
        directory = host_server_state(host.app).services.runtime.state.contexts
        return [
            str(entry.intent.context_id)
            for entry in directory.entries
            if entry.intent.parent_context_id == ContextId(parent_id)
            and entry.phase is ContextProvisioningPhase.READY
        ]

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while not (children := ready()):
            await anyio.sleep(0.05)
    (helper,) = children
    return helper


@pytest.mark.anyio
async def test_a_reclaimed_helper_ends_its_shell_session_and_reopens_without_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, (_HAND_OFF, _OPENS)) as inference:
        async with open_lane_host(root) as host:
            await permitted_personal_context(host)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep a shell session",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("shell-session"),
            )
            assert isinstance(created, Success), created
            workspace_id = str(created.unwrap().context_id)
            helper_id = await _helper(host, workspace_id)
            first = await _settled(host, helper_id, 0, "the helper reclaimed")
            assert _closed(first), inference_read_facts(first)
            assert _returned(first) == "opened"

            inference.enqueue_response(_AFTER_REOPEN)
            await post_directed_message(host, helper_id, "Use it again.")
            again = await _settled(
                host, helper_id, _ended(first), "the reopened helper reclaimed"
            )

            assert _closed(again), inference_read_facts(again)
            assert inference_read_facts(again)[-1].error is None
            assert _returned(again) == "refused"
