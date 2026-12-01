"""A return is refused while any WorkItem of the Context is open.

Each case is a real Agent run against a scripted provider on one Host. A return
with a WorkItem in progress fails its Step with a SUCCEED boundary refusal that
names the item, and the same Run continues; completing or cancelling the item
lets the return settle the Run with its value. An item an earlier Run of the
same Context left open holds a later Run's return too.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import (
    observed_once,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkPhase
from perdura.kernel.execution.models import ErrorCategory, StepTerminalKind
from perdura.kernel.run.boundary_refusal import (
    RunBoundaryKind,
    RunBoundaryNextAction,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextId
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-return-waits-for-open-work"),
]

_OBSERVATION_KEY = "a-return-waits-for-open-work"

_ITEM_GOAL = "hold work in progress across the return"
_START_WORK = f"""held_work = await work.create(
    goal={_ITEM_GOAL!r},
    refs=[me.mailbox[0][0]],
    done_when=["the return was observed"],
)
await held_work.start()
"""

_RETURN_WITH_WORK_OPEN = execute_python_turn(
    "Starting work and returning while it is open.",
    _START_WORK + 'return {"closed": "never"}',
)
_COMPLETE_THEN_RETURN = execute_python_turn(
    "Completing the work, then returning.",
    'await held_work.complete()\nreturn {"closed": "completed"}',
)
_CANCEL_THEN_RETURN = execute_python_turn(
    "Starting work, cancelling it, then returning.",
    _START_WORK + 'await held_work.cancel()\nreturn {"closed": "cancelled"}',
)
_FAIL_WITH_WORK_OPEN = execute_python_turn(
    "Starting work and failing while it is open.",
    _START_WORK + 'raise RunFailed("stopped with work open")',
)
_RETURN_IN_A_LATER_RUN = execute_python_turn(
    "Returning in a later execution.", 'return {"closed": "never"}'
)
_CANCEL_THE_EARLIER_WORK = execute_python_turn(
    "Cancelling the earlier work, then returning.",
    'await held_work.cancel()\nreturn {"closed": "earlier"}',
)

_OPEN = "return-with-work-open"
_CANCELLED = "cancel-then-return"
_EARLIER = "earlier-run-left-work-open"
_TURNS = (
    _RETURN_WITH_WORK_OPEN,
    _COMPLETE_THEN_RETURN,
    _CANCEL_THEN_RETURN,
    _FAIL_WITH_WORK_OPEN,
    _RETURN_IN_A_LATER_RUN,
    _CANCEL_THE_EARLIER_WORK,
)


def _state(host: LaneHost, context_id: str) -> ContextState:
    return host_server_state(host.app).services.runtime.resident_state(
        ContextId(context_id)
    )


async def _create(host: LaneHost, name: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=name,
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"context:{name}"),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _goal_settled(host: LaneHost, context_id: str) -> JsonObject:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
        what="the Context goal outcome",
    )
    completion = await host.sdk.contexts.completion(SDKContextId(context_id))
    assert isinstance(completion, Success), completion
    report = completion.unwrap()
    return {"status": report.status.value, "output": report.output}


def _run_report(state: ContextState, run_index: int) -> JsonObject:
    """Each Step of one Run, and the boundary refusal a failed one carries."""

    run = state.runs[run_index]
    steps: list[JsonObject] = []
    for step in state.steps:
        if step.run_id != run.invocation.run_id or step.terminal is None:
            continue
        error = step.terminal.error
        refusal = None if error is None else error.boundary_refusal
        steps.append(
            {
                "kind": step.terminal.kind.value,
                "category": None if error is None else error.category.value,
                "boundary": None if refusal is None else refusal.boundary.value,
                "held_by": []
                if refusal is None
                else [
                    {
                        "names_the_item": _ITEM_GOAL in held.goal,
                        "phase": held.phase.value,
                        "next_action": held.next_action.value,
                    }
                    for held in refusal.held_by
                ],
            }
        )
    return {"phase": run.phase.value, "steps": steps}


async def _follow_up(host: LaneHost, context_id: str, text: str) -> None:
    runs_before = len(_state(host, context_id).runs)
    channel = operator_channel_id(ContextId(context_id))
    posted = await host.http.post(
        f"/api/v1/contexts/{context_id}/channels/{channel}/messages",
        json={"message": text},
        headers=headers(text, text),
    )
    assert posted.status_code == 200, posted.text
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: len(snapshot.runs) > runs_before
        and snapshot.runs[-1].phase
        in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
        what="the message-admitted execution to settle",
    )


async def _three_contexts(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(store_root, monkeypatch, _TURNS):
        async with open_lane_host(store_root) as host:
            observed: JsonObject = {}
            for name in (_OPEN, _CANCELLED):
                context_id = await _create(host, name)
                goal = await _goal_settled(host, context_id)
                observed[name] = {
                    "goal": goal,
                    "runs": [_run_report(_state(host, context_id), 0)],
                }
            context_id = await _create(host, _EARLIER)
            first_goal = await _goal_settled(host, context_id)
            await _follow_up(host, context_id, "Report again.")
            later_goal = await _goal_settled(host, context_id)
            state = _state(host, context_id)
            observed[_EARLIER] = {
                "first_goal": first_goal,
                "goal": later_goal,
                "runs": [_run_report(state, 0), _run_report(state, 1)],
            }
            return observed


async def _observed(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _three_contexts(attempt_root, monkeypatch),
    )
    case = observation[name]
    assert isinstance(case, dict), name
    return case


_HELD_BY_THE_ACTIVE_ITEM = [
    {
        "names_the_item": True,
        "phase": WorkPhase.ACTIVE.value,
        "next_action": RunBoundaryNextAction.OPEN_AT_RETURN.value,
    }
]
_REFUSED_RETURN = {
    "kind": StepTerminalKind.FAILED.value,
    "category": ErrorCategory.POLICY_DENIED.value,
    "boundary": RunBoundaryKind.SUCCEED.value,
    "held_by": _HELD_BY_THE_ACTIVE_ITEM,
}
_SETTLING_STEP = {
    "kind": StepTerminalKind.COMPLETED.value,
    "category": None,
    "boundary": None,
    "held_by": [],
}


@pytest.mark.anyio
async def test_a_return_with_work_in_progress_is_refused_until_it_completes(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _observed(module_temp_root, monkeypatch, _OPEN)

    # One Run: the refused return did not settle it, the next Step did.
    assert case["runs"] == [
        {
            "phase": RunPhase.SUCCEEDED.value,
            "steps": [_REFUSED_RETURN, _SETTLING_STEP],
        }
    ]
    assert case["goal"] == {
        "status": ContextGoalStatus.RETURNED.value,
        "output": {"closed": "completed"},
    }


@pytest.mark.anyio
async def test_a_return_after_cancelling_the_work_settles(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _observed(module_temp_root, monkeypatch, _CANCELLED)

    assert case["runs"] == [
        {"phase": RunPhase.SUCCEEDED.value, "steps": [_SETTLING_STEP]}
    ]
    assert case["goal"] == {
        "status": ContextGoalStatus.RETURNED.value,
        "output": {"closed": "cancelled"},
    }


@pytest.mark.anyio
async def test_work_an_earlier_run_left_open_holds_a_later_return(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = await _observed(module_temp_root, monkeypatch, _EARLIER)

    first_goal = case["first_goal"]
    assert isinstance(first_goal, dict)
    assert first_goal["status"] == ContextGoalStatus.FAILED.value
    first_run, later_run = case["runs"]
    assert isinstance(first_run, dict)
    assert first_run["phase"] == RunPhase.FAILED.value
    assert later_run == {
        "phase": RunPhase.SUCCEEDED.value,
        "steps": [_REFUSED_RETURN, _SETTLING_STEP],
    }
    assert case["goal"] == {
        "status": ContextGoalStatus.RETURNED.value,
        "output": {"closed": "earlier"},
    }


@pytest.mark.anyio
async def test_a_completed_then_reopened_item_holds_the_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        execute_python_turn(
            "Complete and reopen before returning.",
            _START_WORK
            + 'await held_work.complete()\nawait held_work.start()\nreturn {"closed": "never"}',
        ),
        _COMPLETE_THEN_RETURN,
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context_id = await _create(host, "reopened-work")
            assert (await _goal_settled(host, context_id))["status"] == "returned"
            state = _state(host, context_id)
            refused = tuple(
                step
                for step in state.steps
                if step.terminal is not None
                and step.terminal.error is not None
                and step.terminal.error.boundary_refusal is not None
            )
            assert len(refused) == 1
            refusal = refused[0].terminal.error.boundary_refusal
            assert refusal.boundary is RunBoundaryKind.SUCCEED
            assert all(held.phase is WorkPhase.ACTIVE for held in refusal.held_by)
            assert all(item.phase is WorkPhase.COMPLETED for item in state.work.items)
