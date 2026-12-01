"""A msg action's ``event.fired`` item states what happened.

The owner Task reads the facts of the firing as ``item.gist["event"]``: the
path and change kind of a file firing, the schedule facts of a timer firing.
Both are read by the woken Step from its own Mailbox, through the Public HTTP
run API with a real sandbox. One Run takes both firings in turn: the Step the
file firing wakes reads it and arms the timer, and the Step the timer wakes
reads that firing.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_result
from helpers.grounded_work_prelude import (
    GROUNDED_WORK_PRELUDE_STEPS,
    grounded_programs,
)
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.json_narrowing import as_dict
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.runtime_budgets import FILE_NOTIFICATION_BACKSTOP_SECONDS
from helpers.tool_sandbox_lane_support import (
    observed_once,
    read_written_json_object,
)
from perdura.abi.json import JsonObject
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalResult,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.events"),
    pytest.mark.xdist_group("an-event-firing-states-what-happened"),
]

_OBSERVATION_KEY = "an-event-firing-states-what-happened"

_WATCH_AND_WRITE = execute_python_turn(
    "Watching an inbox and writing into it.",
    """from pathlib import Path

subscription = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    action=events.action.msg(text="the inbox changed"),
)
workdir = Path(me.workspace)
(workdir / "inbox").mkdir(parents=True, exist_ok=True)
(workdir / "inbox" / "hit.txt").write_text("a match\\n", encoding="utf-8")
await scenario_work.wait(subscription, timeout=__WATCH_OBSERVATION_SECONDS__)
await suspend()""",
).replace("__WATCH_OBSERVATION_SECONDS__", repr(FILE_NOTIFICATION_BACKSTOP_SECONDS))

_READ_THE_FIRING = """fired = [
    item.gist for item in me.mailbox[me.step] if item.meta["name"] == "event.fired"
]
"""

_READ_THE_FILE_FIRING_AND_ARM_A_TIMER = execute_python_turn(
    "Reading the file firing and arming one relative timer.",
    _READ_THE_FIRING
    + """file_firing = {"fired": fired, "subscription_id": subscription.subscription_id}
subscription = await events.subscribe(
    source=events.source.timer.after(0.5),
    action=events.action.msg(text="the timer fired"),
)
await scenario_work.wait(subscription)
await suspend()""",
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds only the fixed mailbox firing read, scenario Work cancellation and JSON report write; no caller code, dependency installation or launch environment is accepted.",
)
def _report_the_timer_firing_program() -> ExecutePythonTurn:
    return execute_python_turn(
        "Reading the timer firing from this Step's Mailbox.",
        _READ_THE_FIRING
        + """await scenario_work.cancel()
firing_report = {
    "file": file_firing,
    "timer": {"fired": fired, "subscription_id": subscription.subscription_id},
}
"""
        + written_report_return("firing_report", return_value=None).removesuffix(
            "return\n"
        ),
    )


_REPORT_THE_TIMER_FIRING = _report_the_timer_firing_program()


async def _run(client: Client, task: str, store_root: Path) -> ContextGoalResult:
    created = await client.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"event-owner:{task}"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_context_result(
        client, RemoteContextId(created.unwrap().context_id)
    )
    if not isinstance(result, Success):
        snapshot = await read_test_context_state(
            store_root, ContextId(created.unwrap().context_id)
        )
        raise AssertionError(
            (
                result,
                [(run.phase.value, repr(run.error)) for run in snapshot.runs],
                [
                    (str(item.request.name), item.phase.value, repr(item.error))
                    for item in snapshot.operations.operations
                ],
                [repr(step.terminal) for step in snapshot.steps],
            )
        )
    return result.unwrap()


async def _both_firings(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    task = "watch an inbox, then arm a timer, and read each firing"
    async with scripted_inference(
        store_root,
        monkeypatch,
        grounded_programs(
            _WATCH_AND_WRITE,
            _READ_THE_FILE_FIRING_AND_ARM_A_TIMER,
            _REPORT_THE_TIMER_FIRING,
            execute_python_turn(
                "Finish after recording both firing facts.", "return True"
            ),
        ),
    ):
        async with open_test_http_client(store_root) as client:
            run = await _run(client, task, store_root)
            assert run.status is ContextGoalStatus.RETURNED, run.error
            return await read_written_json_object(
                store_root,
                ContextId(run.context_id),
                context=task,
                step_index=GROUNDED_WORK_PRELUDE_STEPS + 2,
            )


async def _sole_firing(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> tuple[dict[str, object], str]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _both_firings(attempt_root, monkeypatch),
    )
    report = as_dict(observation[source], description=f"{source} firing report")
    fired = report["fired"]
    assert isinstance(fired, list)
    assert len(fired) == 1, fired
    gist = as_dict(fired[0], description="event.fired gist")
    subscription_id = report["subscription_id"]
    assert isinstance(subscription_id, str)
    return (gist, subscription_id)


@pytest.mark.anyio
async def test_a_file_firing_states_its_path_and_change_to_its_owner(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gist, subscription_id = await _sole_firing(module_temp_root, monkeypatch, "file")

    assert gist["subscription"] == "subscription"
    assert gist["subscription_id"] == subscription_id
    assert gist["text"] == "the inbox changed"
    event = gist["event"]
    assert isinstance(event, dict)
    assert set(event) == {"kind", "path", "change", "occurred_at"}
    assert event["kind"] == "file"
    assert event["path"] == "inbox/hit.txt"
    assert event["change"] == "created"
    assert datetime.fromisoformat(str(event["occurred_at"])).tzinfo is not None


@pytest.mark.anyio
async def test_a_timer_firing_states_its_schedule_facts_to_its_owner(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gist, subscription_id = await _sole_firing(module_temp_root, monkeypatch, "timer")

    assert gist["subscription"] == "subscription"
    assert gist["subscription_id"] == subscription_id
    assert gist["text"] == "the timer fired"
    event = gist["event"]
    assert isinstance(event, dict)
    assert set(event) == {"kind", "fired_at", "fire_ordinal"}
    assert event["kind"] == "timer"
    assert event["fire_ordinal"] == 1
    assert datetime.fromisoformat(str(event["fired_at"])).tzinfo is not None
