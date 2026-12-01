"""Public Event reads retain their native Context owner and exact firing."""

from __future__ import annotations

import errno
import json
import sqlite3
from collections import Counter
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.computing_step import release_computing_step
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.syscall import EventOperationOrigin, OperationOutcome
from perdura.abi.plugin.data_plane_binding import OwnedDataPlaneSurfaceBinding
from perdura.abi.plugin.events import EventSubscriptionStatus, SubscriptionId
from perdura.bootstrap import context_background_services
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityEventFired,
    DashboardWorkActivityPage,
)
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.message_log.payload_bytes import decode_payload_bytes
from perdura.infra.runtime import event_source_binding
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.event_source_binding import (
    DataPlaneDeclarationsPort,
    EventSourceBindingRuntime,
    EventSourceBindingRuntimePort,
)
from perdura.infra.runtime.file_watch_authority import FileWatchAuthority
from perdura.infra.runtime.native_notification import (
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.primitive.identities import OccurredAt
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

_SCHEDULE_AND_REFUSE = execute_python_turn(
    "Registering future timers, then refusing an impossible cron.",
    """subscription = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=2),
    action=events.action.msg(text="scheduled"),
    name="Morning check",
)
cron_subscription = await events.subscribe(
    source=events.source.timer.cron(
        "30 4 * * *", timezone_name="Asia/Tokyo", max_fires=1
    ),
    action=events.action.msg(text="Tokyo schedule"),
)
try:
    await events.subscribe(
        source=events.source.timer.cron(
            "0 0 30 2 *", timezone_name="UTC", max_fires=1
        ),
        action=events.action.msg(text="never fires"),
    )
except OperationFailure as error:
    rows = await events.list_subscriptions()
    report = {
        "refused": True,
        "error_type": type(error).__name__,
        "error_code": str(error.error.code),
        "impossible_subscription_listed": any(
            row["source"].get("cron_expr") == "0 0 30 2 *" for row in rows
        ),
    }
else:
    report = {
        "refused": False,
        "error_type": "",
        "error_code": "",
        "impossible_subscription_listed": False,
    }

valid_subscription = await events.subscribe(
    source=events.source.timer.cron(
        "30 4 * * *", timezone_name="Asia/Tokyo", max_fires=1
    ),
    action=events.action.msg(text="valid cron after refusal"),
)
report["valid_subscription_id"] = valid_subscription.subscription_id
refused_bounds = []
for constructor, value in (
    (events.source.timer.every, 3600.0),
    (events.source.timer.cron, "0 12 * * *"),
):
    for kwargs in ({}, {"max_fires": 0}, {"max_fires": -1}):
        try:
            constructor(value, **kwargs)
        except Exception:
            refused_bounds.append(True)
        else:
            refused_bounds.append(False)
report["refused_bounds"] = refused_bounds
completed_item = await work.create(
    "Check timer registration", refs=[], done_when="the future timers are registered"
)
await completed_item.start()
completed = await completed_item.complete()
cancelled_item = await work.create(
    "Check unused timer request", refs=[], done_when="the unused request is checked"
)
cancelled = await cancelled_item.cancel()
report["completed_subscriptions"] = completed["active_subscriptions"]
report["cancelled_subscriptions"] = cancelled["active_subscriptions"]
listed = await events.list_subscriptions()
report["listed_ids"] = [row["subscription_id"] for row in listed]
report["runtime_ids"] = [row["subscription_id"] for row in listed if row["origin"] == "runtime"]
report["state_has_subscriptions"] = "active_subscriptions" in (await completed_item.state())
await events.unsubscribe(valid_subscription.subscription_id)
cancelled_again = await cancelled_item.cancel()
report["cancelled_again_subscriptions"] = cancelled_again["active_subscriptions"]

import json
from pathlib import Path
(Path(me.agentdir) / "schedule-report.json").write_text(json.dumps(report), encoding="utf-8")
return True""",
)

_NEAR_TERM_TIMER = execute_python_turn(
    "Register a near-term timer and end current work.",
    """import time
await events.subscribe(
    source=events.source.timer.at(time.time() + 0.5),
    action=events.action.msg(text="race fire"),
)
# A later timer keeps the workspace from being reclaimed before the pause.
await events.subscribe(
    source=events.source.timer.at(time.time() + 3600),
    action=events.action.msg(text="later fire"),
)
await suspend()""",
)

# The fire delivers its message to the Context, and this turn ends the work it
# starts.
_RETURN_AFTER_RACE_FIRE = execute_python_turn(
    "The near-term timer woke the Context.",
    """return True""",
)

_TIMER_FAMILY = execute_python_turn(
    "Registering Context timers that outlive current work.",
    """import time

absolute = await events.subscribe(
    source=events.source.timer.at(time.time() + 2.0),
    action=events.action.msg(text="absolute fire"),
)
bounded = await events.subscribe(
    source=events.source.timer.every(1.0, max_fires=2),
    action=events.action.msg(text="bounded fire"),
)
cancelled_interval = await events.subscribe(
    source=events.source.timer.every(2.0, max_fires=10),
    action=events.action.msg(text="cancelled_interval fire"),
)
outliving = await events.subscribe(
    source=events.source.timer.every(3.0, max_fires=10),
    action=events.action.msg(text="fire after the registering execution settles"),
)
return True""",
)

_NAMED_MINUTE_CRON = execute_python_turn(
    "Waiting for the exact instant named by a UTC cron expression.",
    """subscription = await events.subscribe(
    source=events.source.timer.cron(
        "* * * * *", timezone_name="UTC", max_fires=1
    ),
    action=events.action.msg(text="named minute cron"),
)
await suspend()""",
)

_RETURN_AFTER_CRON = execute_python_turn(
    "The named-minute cron woke the Context.",
    """return True""",
)

_NO_FILE_EVENT = execute_python_turn(
    "Ending current work without a file Event source.",
    """return True""",
)

_WATCH_AND_RETURN = execute_python_turn(
    "Register a Context-owned file subscription and end current work.",
    """subscription = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    action=events.action.msg(text="the inbox changed"),
)
return True""",
)

_WATCH_AND_COMPUTE = execute_python_turn(
    "Register a file subscription and compute until the watcher is observed.",
    """from pathlib import Path
subscription = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    action=events.action.msg(text="the inbox changed"),
)
released = Path(me.agentdir) / "step_released.marker"
while not released.exists():
    pass
await suspend()""",
)

_ACKNOWLEDGE_SOURCE = execute_python_turn(
    "Noted the state of file events.",
    "await suspend()",
)

pytestmark = [
    pytest.mark.contract_family("runtime.events"),
    pytest.mark.no_dashboard_release_input,
]


async def _create_context(host: LaneHost, goal: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal=goal,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=[],
            ),
        ),
        idempotency_key=IdempotencyKey(goal.replace(" ", "-")),
    )
    assert isinstance(created, Success), created
    return ContextId(created.unwrap().context_id)


async def _finish_current_work(host: LaneHost, context_id: ContextId) -> None:
    completed = await wait_for_context_completion(host.sdk, context_id)
    assert isinstance(completed, Success), completed
    report = completed.unwrap()
    assert report.execution_status.value == "idle", report
    assert report.execution_error is None


async def _pause(host: LaneHost, context_id: ContextId) -> None:
    state = await host.http.get(f"/api/v1/contexts/{context_id.root}/state")
    assert state.status_code == 200, state.text
    paused = await host.http.post(
        f"/api/v1/contexts/{context_id.root}:pause",
        json={"expected_revision": state.json()["control_revision"]},
        headers=headers("event-pause", "event-pause"),
    )
    assert paused.status_code == 200, paused.text


def _recorded_name(event: object) -> str | None:
    name = getattr(event, "name", None)
    if name is None:
        return None
    root = getattr(name, "root", None)
    if isinstance(root, str):
        return root
    if isinstance(name, str):
        return name
    raise AssertionError(f"unexpected subscription name: {name!r}")


async def _events(client: Client, context_id: ContextId) -> dict:
    listed = await client.events.list_events(context_id)
    assert isinstance(listed, Success), listed
    return {
        event.action.text: event
        for event in listed.unwrap().root
        if event.origin.value == "agent" and event.action.kind.value == "msg"
    }


def _committed_source_facts(instance_root: Path, context_id: str) -> tuple[str, ...]:
    """The names of the source facts committed to one Context, in commit order."""

    connection = sqlite3.connect(
        str(context_store_path(instance_root, RuntimeContextId(context_id)))
    )
    try:
        rows = connection.execute(
            "SELECT name FROM message_log WHERE name LIKE 'event.source_%' "
            "AND name != 'event.source_condition_failed' ORDER BY seq"
        ).fetchall()
    finally:
        connection.close()
    return tuple(str(name) for (name,) in rows)


def _admitted_wakes(instance_root: Path, context_id: str) -> tuple[str, ...]:
    """The wake Message of each execution admitted for one Context, in order."""

    connection = sqlite3.connect(
        str(context_store_path(instance_root, RuntimeContextId(context_id)))
    )
    try:
        rows = connection.execute(
            "SELECT data_json FROM message_log WHERE name = 'run.admitted' ORDER BY seq"
        ).fetchall()
    finally:
        connection.close()
    return tuple(
        str(
            json.loads(decode_payload_bytes(data))["run"]["invocation"][
                "wake_message_id"
            ]
        )
        for (data,) in rows
    )


def _source_fact_id(instance_root: Path, context_id: str, name: str) -> str:
    connection = sqlite3.connect(
        str(context_store_path(instance_root, RuntimeContextId(context_id)))
    )
    try:
        (row,) = connection.execute(
            "SELECT message_id FROM message_log WHERE name = ?", (name,)
        ).fetchall()
    finally:
        connection.close()
    return str(row[0])


async def _activity(client: Client, context_id: ContextId, event_id: str) -> list:
    result = await client.events.list_event_activity(context_id, event_id=event_id)
    assert isinstance(result, Success), result
    return list(result.unwrap().root)


@pytest.mark.anyio
async def test_the_public_schedule_is_read_from_the_exact_context_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "public-event-schedule"
    async with scripted_inference(store_root, monkeypatch, (_SCHEDULE_AND_REFUSE,)):
        async with open_lane_host(store_root) as host:
            context_id = await _create_context(host, "register future Context timers")
            await _finish_current_work(host, context_id)
            by_text = await _events(host.sdk, context_id)
            event = by_text["scheduled"]
            cron = by_text["Tokyo schedule"]
            for subscription in (event, cron):
                assert subscription.owner_context_id == context_id.root
                assert subscription.source.kind.value == "timer"
                assert subscription.next_fire_at is not None
            assert cron.source.timezone_name == "Asia/Tokyo"
            scheduled = await host.sdk.events.list_event_schedule(
                context_id,
                since=time(),
                until=max(event.next_fire_at, cron.next_fire_at) + 1.0,
            )
            assert isinstance(scheduled, Success), scheduled
            occurrences = {
                (occurrence.event_id, occurrence.scheduled_at): occurrence
                for occurrence in scheduled.unwrap().root
            }
            for subscription in (event, cron):
                occurrence = occurrences[
                    (subscription.event_id, subscription.next_fire_at)
                ]
                assert occurrence.owner_context_id == context_id.root
            assert await _activity(host.sdk, context_id, event.event_id) == []
            response = await host.http.get(
                f"/api/v1/contexts/{context_id.root}/files/content",
                params={"root": "agent", "path": "schedule-report.json"},
            )
            assert response.status_code == 200, response.text
            report = json.loads(response.content)
            assert report["refused_bounds"] == [True] * 6
            assert report["state_has_subscriptions"] is False
            expected_ids = {row.event_id for row in by_text.values()}
            runtime_ids = set(report["runtime_ids"])
            assert set(report["listed_ids"]) == expected_ids | runtime_ids
            for key in ("completed_subscriptions", "cancelled_subscriptions"):
                rows = report[key]
                assert len(rows) == len(expected_ids)
                assert all(isinstance(row, str) and row for row in rows)
            assert (
                report["completed_subscriptions"] == report["cancelled_subscriptions"]
            )
            assert report["refused"] is True
            assert report["error_type"] == "OperationFailed"
            assert report["error_code"] == "kernel_operation_refused"
            assert report["impossible_subscription_listed"] is False
            valid = by_text["valid cron after refusal"]
            assert valid.event_id == report["valid_subscription_id"]
            assert valid.source.timezone_name == "Asia/Tokyo"
            assert valid.status.value == "cancelled"
            assert valid.next_fire_at is None
            repeated_rows = report["cancelled_again_subscriptions"]
            retained_events = [
                row for row in by_text.values() if row.event_id != valid.event_id
            ]
            assert {row.event_id for row in retained_events} == expected_ids - {
                valid.event_id
            }
            assert all(row.status.value == "active" for row in retained_events)
            assert all(row.fire_count == 0 for row in retained_events)
            assert all(row.next_fire_at is not None for row in retained_events)
            assert len(repeated_rows) == len(expected_ids) - 1
            assert Counter(repeated_rows) < Counter(report["cancelled_subscriptions"])
            named = by_text["scheduled"]
            unnamed = by_text["Tokyo schedule"]
            assert _recorded_name(named) == "Morning check"
            assert _recorded_name(unnamed) is None
            assert _recorded_name(by_text["valid cron after refusal"]) is None
            assert named.action.text == "scheduled"
            assert unnamed.action.text == "Tokyo schedule"
            named_id = named.event_id
            named_next = named.next_fire_at
            named_source = named.source.model_dump(mode="json")
            named_action = named.action.model_dump(mode="json")
            unnamed_next = unnamed.next_fire_at
            await _assert_dashboard_subscription_names(
                host, context_id, named_id, named_next, named_source
            )
        async with open_lane_host(store_root) as reopened:
            retained = await _events(reopened.sdk, context_id)
            reloaded = retained["scheduled"]
            reloaded_unnamed = retained["Tokyo schedule"]
            assert _recorded_name(reloaded) == "Morning check"
            assert _recorded_name(reloaded_unnamed) is None
            assert _recorded_name(retained["valid cron after refusal"]) is None
            assert reloaded.event_id == named_id
            assert reloaded.next_fire_at == named_next
            assert reloaded.source.model_dump(mode="json") == named_source
            assert reloaded.action.model_dump(mode="json") == named_action
            assert reloaded_unnamed.next_fire_at == unnamed_next
            assert reloaded_unnamed.source.timezone_name == "Asia/Tokyo"
            assert reloaded_unnamed.action.text == "Tokyo schedule"
            assert reloaded_unnamed.status.value == "active"
            await _assert_dashboard_subscription_names(
                reopened, context_id, named_id, named_next, named_source
            )


def _dashboard_agent_events(payload: object) -> dict[str, dict[str, object]]:
    assert isinstance(payload, list)
    shown: dict[str, dict[str, object]] = {}
    for item in payload:
        assert isinstance(item, dict)
        if item.get("origin") != "agent":
            continue
        action = item.get("action")
        assert isinstance(action, dict)
        text = action.get("text")
        if isinstance(text, str):
            shown[text] = item
    return shown


async def _assert_dashboard_subscription_names(
    host: LaneHost,
    context_id: ContextId,
    named_id: str,
    named_next: float | None,
    named_source: dict[str, object],
) -> None:
    response = await host.http.get(f"/ui-api/v1/contexts/{context_id.root}/events")
    assert response.status_code == 200, response.text
    shown = _dashboard_agent_events(response.json())
    named = shown["scheduled"]
    unnamed = shown["Tokyo schedule"]
    assert named["name"] == "Morning check"
    assert named["event_id"] == named_id
    assert named["next_fire_at"] == named_next
    assert named["status"] == "active"
    action = named["action"]
    source = named["source"]
    assert isinstance(action, dict)
    assert isinstance(source, dict)
    assert action["text"] == "scheduled"
    assert source["kind"] == "timer"
    assert source["schedule"] == "every"
    assert source["seconds"] == named_source["seconds"]
    assert unnamed["name"] is None
    assert unnamed["status"] == "active"
    unnamed_source = unnamed["source"]
    unnamed_action = unnamed["action"]
    assert isinstance(unnamed_source, dict)
    assert isinstance(unnamed_action, dict)
    assert unnamed_action["text"] == "Tokyo schedule"
    assert unnamed_source["timezone_name"] == "Asia/Tokyo"
    assert unnamed_source["cron_expr"] == "30 4 * * *"
    assert unnamed["next_fire_at"] is not None


@pytest.mark.anyio
async def test_a_cron_fires_at_the_instant_its_expression_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "public-event-named-minute-cron"
    # The same controlled schedule clock the neighboring restart test uses.
    # It stays at the wall instant until the subscription records the minute
    # the expression names, then moves to that instant. The fire's occurred_at
    # is that command time.
    now = OccurredAt(time())
    changed = anyio.Event()

    async def wait_until(_clock: SystemScheduleClock, due_at: OccurredAt) -> None:
        while due_at > now:
            await changed.wait()

    def command_time(_runtime: ContextHostRuntime) -> OccurredAt:
        return now

    async def advance_to(instant: float) -> None:
        nonlocal now, changed
        now = OccurredAt(instant)
        previous = changed
        changed = anyio.Event()
        previous.set()

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(ContextHostRuntime, "command_time", command_time)
    async with scripted_inference(
        root, monkeypatch, (_NAMED_MINUTE_CRON, _RETURN_AFTER_CRON)
    ) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "fire at the named UTC cron minute"
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id.root,
                    predicate=lambda state: any(
                        getattr(event.subscription.action, "text", None)
                        == "named minute cron"
                        for event in state.events.subscriptions
                    ),
                    what="the named-minute cron subscription to be recorded",
                )
                scheduled = (await _events(host.sdk, context_id))["named minute cron"]
                assert scheduled.next_fire_at is not None
                await advance_to(scheduled.next_fire_at)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id.root,
                    predicate=lambda state: any(
                        event.fire_count >= 1
                        and getattr(event.subscription.action, "text", None)
                        == "named minute cron"
                        for event in state.events.subscriptions
                    ),
                    what="the named-minute cron to fire",
                )
                await _finish_current_work(host, context_id)
            event = (await _events(host.sdk, context_id))["named minute cron"]
            (fired,) = await _activity(host.sdk, context_id, event.event_id)
            assert fired.root.event_id == event.event_id
            assert fired.root.execution.kind.value == "msg"
            assert fired.root.execution.owner_context_id == context_id.root
            assert fired.root.outcome is None
            assert fired.root.occurred_at % 60.0 <= 10.0
            assert event.status.value == "exhausted"
    assert inference.request_count == 2


@pytest.mark.anyio
async def test_pause_commits_the_control_revision_observed_before_a_timer_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pause-after-timer-fire"
    async with scripted_inference(
        root, monkeypatch, (_NEAR_TERM_TIMER, _RETURN_AFTER_RACE_FIRE)
    ) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "pause after a timer fire advances work"
            )
            # The timer may fire before or after the subscribing execution
            # suspends; its pending goal remains eligible at either boundary.
            first = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[0].phase.value == "waiting",
                what="the Run that registered the timer to suspend",
            )
            assert first.runs[0].error is None
            state = await host.http.get(f"/api/v1/contexts/{context_id.root}/state")
            assert state.status_code == 200, state.text
            observed = state.json()["control_revision"]
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda snapshot: any(
                    event.fire_count >= 1
                    and getattr(event.subscription.action, "text", None) == "race fire"
                    for event in snapshot.events.subscriptions
                ),
                what="the timer to fire after the pause observation",
            )
            # The fire admits a new execution that returns before the pause;
            # the subscribing execution remains permanently suspended.
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda snapshot: inference.request_count == 2
                and tuple(run.phase.value for run in snapshot.runs)
                == ("waiting", "succeeded"),
                what="the turn the timer fire delivered to settle",
            )
            assert any(
                event.status is EventSubscriptionStatus.ACTIVE
                and getattr(event.subscription.action, "text", None) == "later fire"
                for event in settled.events.subscriptions
            )
            after_fire = await host.http.get(
                f"/api/v1/contexts/{context_id.root}/state"
            )
            assert after_fire.status_code == 200, after_fire.text
            assert after_fire.json()["control_revision"] == observed
            paused = await host.http.post(
                f"/api/v1/contexts/{context_id.root}:pause",
                json={"expected_revision": observed},
                headers=headers("event-pause-after-fire", "event-pause-after-fire"),
            )
            assert paused.status_code == 200, paused.text
            body = paused.json()
            assert body["status"] == "paused"
            assert body["control_revision"] == observed + 1


@pytest.mark.anyio
async def test_context_timers_fire_exactly_their_public_occurrences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "public-event-timers"
    async with scripted_inference(root, monkeypatch, (_TIMER_FAMILY,)):
        async with open_lane_host(root) as host:
            context_id = await _create_context(host, "record Context timer fires")
            await _finish_current_work(host, context_id)
            await _pause(host, context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: sum(
                    event.fire_count >= 2
                    for event in state.events.subscriptions
                    if getattr(event.subscription.action, "text", None)
                    in {"bounded fire", "cancelled_interval fire"}
                )
                == 2,
                what="the bounded and cancelled_interval intervals to fire twice",
            )
            by_text = await _events(host.sdk, context_id)
            absolute = by_text["absolute fire"]
            bounded = by_text["bounded fire"]
            cancelled_interval = by_text["cancelled_interval fire"]
            outliving = by_text["fire after the registering execution settles"]
            cancelled = await host.sdk.events.cancel_event(
                context_id,
                cancelled_interval.event_id,
                idempotency_key=IdempotencyKey("cancel-cancelled_interval"),
            )
            assert isinstance(cancelled, Success), cancelled
            before = await _events(host.sdk, context_id)
            fires_at_cancel = before["cancelled_interval fire"].fire_count
            outliving_at_cancel = before[
                "fire after the registering execution settles"
            ].fire_count
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: state.events.require(
                    SubscriptionId(outliving.event_id)
                ).fire_count
                > outliving_at_cancel,
                what="the active timer to fire after cancellation of its sibling",
            )
            after = await _events(host.sdk, context_id)
            assert after["cancelled_interval fire"].fire_count == fires_at_cancel
            assert after["cancelled_interval fire"].status.value == "cancelled"
            assert after["bounded fire"].fire_count == 2
            assert after["bounded fire"].status.value == "exhausted"
            assert (
                after["fire after the registering execution settles"].status.value
                == "active"
            )
            assert outliving.owner_context_id == context_id.root
            (recorded_fire,) = await _activity(host.sdk, context_id, absolute.event_id)
            assert recorded_fire.root.occurrence.kind.value == "timer"
            assert recorded_fire.root.event_id == absolute.event_id
            bounded_fires = await _activity(host.sdk, context_id, bounded.event_id)
            assert len(bounded_fires) == 2
            assert all(
                item.root.execution.kind.value == "msg" for item in bounded_fires
            )
            response = await host.http.get(
                f"/ui-api/v1/contexts/{context_id.root}/activity",
                params={"filter": "events", "limit": 50},
                headers=headers("absolute-timer-work-activity"),
            )
            assert response.status_code == 200, response.text
            page = DashboardWorkActivityPage.model_validate_json(response.content)
            assert page.context_id == context_id.root
            assert page.filter == "events"
            assert [
                (
                    item.message_id,
                    item.detail.context_id,
                    item.detail.event_id,
                    item.detail.activity_id,
                )
                for item in page.items
                if isinstance(item, DashboardWorkActivityEventFired)
                and item.event_id == absolute.event_id
            ] == [
                (
                    recorded_fire.root.activity_id,
                    context_id.root,
                    absolute.event_id,
                    recorded_fire.root.activity_id,
                )
            ]


@pytest.mark.anyio
async def test_scheduled_shells_fold_into_activity_and_the_registering_items_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "scheduled-shell"
    now = OccurredAt(time())
    changed = anyio.Event()

    async def wait_until(_clock: SystemScheduleClock, _due_at: OccurredAt) -> None:
        nonlocal changed
        await changed.wait()
        changed = anyio.Event()

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _runtime: now)
    register = execute_python_turn(
        "Register the workspace check and complete its setup.",
        """item = await work.create("Schedule the check", refs=[me.context], done_when="The check is scheduled.")
await item.start()
await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=3),
    action=events.action.spawn(["bash", "-c", "printf check >> timer-check.txt"]),
    name="Workspace check",
)
await item.complete()
return True""",
    )
    async with scripted_inference(root, monkeypatch, (register,)) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create_context(host, "Schedule a workspace check")
            await _finish_current_work(host, context_id)
            server = host_server_state(host.app)
            before = await wait_for_context_state(
                server,
                context_id=context_id.root,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="the registration Run to settle",
            )
            (item,) = before.work.items
            calls = inference.request_count
            previous = before.log_position
            for count in (1, 2):
                listed = await host.sdk.events.list_events(context_id)
                assert isinstance(listed, Success), listed
                (event,) = (
                    row
                    for row in listed.unwrap().root
                    if row.action.kind.value == "spawn"
                )
                assert event.next_fire_at is not None
                now = OccurredAt(event.next_fire_at)
                changed.set()
                after = await wait_for_context_state(
                    server,
                    context_id=context_id.root,
                    predicate=lambda state, expected=count: sum(
                        isinstance(operation.origin, EventOperationOrigin)
                        and operation.outcome is OperationOutcome.SUCCEEDED
                        for operation in state.operations.operations
                    )
                    == expected,
                    what="the scheduled shell to settle",
                )
                assert len(after.runs) == len(before.runs)
                assert len(after.steps) == len(before.steps)
                assert inference.request_count == calls
                with sqlite3.connect(
                    context_store_path(root, RuntimeContextId(context_id.root))
                ) as database:
                    rows = database.execute(
                        "SELECT name FROM message_log WHERE seq > ? AND seq <= ? ORDER BY seq",
                        (previous, after.log_position),
                    ).fetchall()
                assert rows == [
                    ("event.fired",),
                    ("syscall.requested",),
                    ("syscall.execution_started",),
                    ("syscall.succeeded",),
                ]
                previous = after.log_position

            marker = (
                context_workspace_root(root, RuntimeContextId(context_id.root))
                / "timer-check.txt"
            )
            assert marker.read_text(encoding="utf-8") == "checkcheck"
            assert len(await _activity(host.sdk, context_id, event.event_id)) == 2
            activity = await host.http.get(
                f"/ui-api/v1/contexts/{context_id.root}/activity",
                params={"filter": "events"},
            )
            assert activity.status_code == 200, activity.text
            page = DashboardWorkActivityPage.model_validate_json(activity.content)
            (folded,) = (
                row
                for row in page.items
                if isinstance(row, DashboardWorkActivityEventFired)
                and row.event_id == event.event_id
            )
            assert folded.spawn is not None
            assert folded.spawn.occurrence_count == folded.spawn.attempted_count == 2
            assert folded.spawn.executing_seconds > 0
            receipt = await host.http.get(
                f"/ui-api/v1/contexts/{context_id.root}/receipts/{item.work_item_id}"
            )
            assert receipt.status_code == 200, receipt.text
            assert [
                row["spawn"] for row in receipt.json()["activity"] if row.get("spawn")
            ] == [folded.spawn.model_dump(mode="json")]
            directory = await host.http.get(
                f"/ui-api/v1/contexts/{context_id.root}/receipts"
            )
            assert directory.status_code == 200, directory.text
            totals = directory.json()
            (item_receipt,) = totals["items"]
            assert totals["unattributed"]["active_seconds"] > 0
            assert totals["totals"]["active_seconds"] == pytest.approx(
                item_receipt["summary"]["active_seconds"]
                + totals["unattributed"]["active_seconds"]
            )


def _bounded_fires(state: ContextState) -> int:
    return max(
        (
            event.fire_count
            for event in state.events.subscriptions
            if getattr(event.subscription.action, "text", None) == "bounded restart"
        ),
        default=0,
    )


def _each_firing_parked(state: ContextState) -> bool:
    """The registering Step and one Step per firing so far have all settled."""

    return len(state.steps) > _bounded_fires(state) and all(
        step.terminal is not None for step in state.steps
    )


@pytest.mark.anyio
async def test_a_partial_timer_bound_survives_host_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "bounded-timer-restart"
    # Advance the public schedule clock one due instant at a time. The real
    # Host scheduler still owns reconciliation and every firing's admission.
    now = OccurredAt(time())
    changed = anyio.Event()

    async def wait_until(_clock: SystemScheduleClock, _due_at: OccurredAt) -> None:
        # Wake reconciliation once per explicit timer advance, including when
        # the nearest deadline belongs to the separate idle wall clock.
        nonlocal changed
        await changed.wait()
        changed = anyio.Event()

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _runtime: now)

    async def fire_next(host: LaneHost, context_id: ContextId) -> None:
        nonlocal now
        event = (await _events(host.sdk, context_id))["bounded restart"]
        assert event.next_fire_at is not None
        now = OccurredAt(event.next_fire_at)
        changed.set()

    register = execute_python_turn(
        "Register a three-fire timer and park.",
        """await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=3),
    action=events.action.msg(text="bounded restart"),
)
await suspend()""",
    )
    park = execute_python_turn("Wait for the next bounded firing.", "await suspend()")
    finish = execute_python_turn("All three firings arrived.", "return True")
    async with scripted_inference(root, monkeypatch, (register, park, park, finish)):
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "resume a partially consumed timer"
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: bool(state.events.subscriptions)
                and _each_firing_parked(state),
                what="the registering Step to park with its timer",
            )
            await fire_next(host, context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: _bounded_fires(state) == 1
                and _each_firing_parked(state),
                what="the first firing and its parked Step",
            )
            before = (await _events(host.sdk, context_id))["bounded restart"]
            assert before.fire_count == 1
        async with open_lane_host(root) as reopened:
            recovered = (await _events(reopened.sdk, context_id))["bounded restart"]
            assert recovered.fire_count == 1
            assert recovered.event_id == before.event_id
            await fire_next(reopened, context_id)
            await wait_for_context_state(
                host_server_state(reopened.app),
                context_id=context_id.root,
                predicate=lambda state: _bounded_fires(state) == 2
                and _each_firing_parked(state),
                what="the second firing and its parked Step",
            )
            await fire_next(reopened, context_id)
            finished = await wait_for_context_state(
                host_server_state(reopened.app),
                context_id=context_id.root,
                predicate=lambda state: _bounded_fires(state) == 3
                and state.record.goal_outcome is not None,
                what="the remaining two firings and the Run the last one starts",
            )
            await _finish_current_work(reopened, context_id)
            assert len(finished.steps) == 4
            after = (await _events(reopened.sdk, context_id))["bounded restart"]
            assert after.event_id == before.event_id
            assert after.fire_count == 3
            assert after.status.value == "exhausted"
            assert after.next_fire_at is None
            assert len(await _activity(reopened.sdk, context_id, after.event_id)) == 3


@pytest.mark.anyio
async def test_a_file_fire_is_projected_with_its_context_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "public-event-file-fire"
    async with scripted_inference(root, monkeypatch, (_WATCH_AND_RETURN,)):
        async with open_lane_host(root) as host:
            context_id = await _create_context(host, "watch the Context workspace")
            await _finish_current_work(host, context_id)
            await _pause(host, context_id)
            event = (await _events(host.sdk, context_id))["the inbox changed"]
            inbox = (
                context_workspace_root(root, RuntimeContextId(context_id.root))
                / "inbox"
            )
            inbox.mkdir(parents=True, exist_ok=True)
            (inbox / "hit.txt").write_text("a matching file\n", encoding="utf-8")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: state.events.require(
                    SubscriptionId(event.event_id)
                ).fire_count
                == 1,
                what="the Context file subscription to fire",
            )
            (activity,) = await _activity(host.sdk, context_id, event.event_id)
            assert activity.root.kind.value == "fired"
            assert activity.root.event_id == event.event_id
            assert activity.root.occurrence.path == "inbox/hit.txt"
            assert activity.root.occurrence.change.value == "created"
            assert activity.root.outcome is None
            assert activity.root.execution.kind.value == "msg"
            assert activity.root.execution.owner_context_id == context_id.root


def _omit_resident_content_watches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inject empty declarations so these cases isolate Agent file sources."""

    async def empty(_run: RunRecord) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
        return ()

    def bind(
        *,
        runtime: EventSourceBindingRuntimePort,
        declarations: DataPlaneDeclarationsPort,
        file_sources: FileWatchAuthority,
    ) -> EventSourceBindingRuntime:
        return EventSourceBindingRuntime(
            runtime=runtime, declarations=empty, file_sources=file_sources
        )

    monkeypatch.setattr(context_background_services, "EventSourceBindingRuntime", bind)


@pytest.mark.anyio
async def test_a_context_with_no_file_subscription_asks_for_no_watcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class UnexpectedNotifications:
        def __init__(self, _roots: object) -> None:
            raise AssertionError("no file Event source asked for an OS watcher")

    _omit_resident_content_watches(monkeypatch)
    monkeypatch.setattr(
        event_source_binding, "NativeNotifications", UnexpectedNotifications
    )
    root = tmp_path / "public-event-no-file-subscription"
    async with scripted_inference(root, monkeypatch, (_NO_FILE_EVENT,)):
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "finish without a file Event subscription"
            )
            await _finish_current_work(host, context_id)


@pytest.mark.anyio
async def test_a_refused_file_watcher_is_stated_retried_and_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A watch quota refusal leaves the run and Event available and is not silent.

    The Context is told its file events are unavailable, the Dashboard shows
    the file subscription unavailable, the watch is retried in the background,
    and once the OS grants it the Context is told and the subscription is ready.
    """

    watch_attempted = anyio.Event()
    quota_freed = False
    granted = event_source_binding.NativeNotifications

    def quota_limited_notifications(
        roots: tuple[NativeNotificationRoot, ...],
    ) -> NativeNotifications:
        watch_attempted.set()
        if not quota_freed:
            raise OSError(
                errno.ENOSPC, "inotify watch quota reached", str(roots[0].host_path)
            )
        return granted(roots)

    _omit_resident_content_watches(monkeypatch)
    monkeypatch.setattr(
        event_source_binding, "NativeNotifications", quota_limited_notifications
    )
    root = tmp_path / "public-event-refused-watcher"
    async with scripted_inference(
        root,
        monkeypatch,
        (_WATCH_AND_COMPUTE, _ACKNOWLEDGE_SOURCE, _ACKNOWLEDGE_SOURCE),
    ):
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "continue after a file watcher refusal"
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await watch_attempted.wait()
                # Stated while the execution that subscribed is still running.
                while not _committed_source_facts(root, context_id.root):
                    await anyio.sleep(0.05)
            release_computing_step(
                context_shared_root(root, RuntimeContextId(context_id.root))
            )
            await _wait_for_suspended_work(host, context_id)
            event = (await _events(host.sdk, context_id))["the inbox changed"]
            assert event.status.value == "active"
            assert _committed_source_facts(root, context_id.root) == (
                "event.source_unavailable",
            )
            assert await _dashboard_source_runtime(host, context_id) == "unavailable"
            # The subscribing execution suspended with its goal still pending;
            # the unread source fact admits the next execution.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_admitted_wakes(root, context_id.root)) < 2:
                    await anyio.sleep(0.05)
            assert _admitted_wakes(root, context_id.root)[-1] == _source_fact_id(
                root, context_id.root, "event.source_unavailable"
            )
            await _wait_for_suspended_work(host, context_id)

            quota_freed = True
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_committed_source_facts(root, context_id.root)) < 2:
                    await anyio.sleep(0.05)
            assert _committed_source_facts(root, context_id.root) == (
                "event.source_unavailable",
                "event.source_restored",
            )
            assert await _dashboard_source_runtime(host, context_id) == "ready"
            # The restored fact reached a suspended Context with a pending
            # goal and therefore admitted an execution of its own.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_admitted_wakes(root, context_id.root)) < 3:
                    await anyio.sleep(0.05)
            assert _admitted_wakes(root, context_id.root)[-1] == _source_fact_id(
                root, context_id.root, "event.source_restored"
            )
            await _wait_for_suspended_work(host, context_id)


async def _wait_for_suspended_work(host: LaneHost, context_id: ContextId) -> None:
    suspended = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id.root,
        predicate=lambda state: bool(state.runs)
        and state.runs[-1].phase.value in {"waiting", "failed"},
        what="the pending goal to suspend after observing its source state",
    )
    assert suspended.runs[-1].phase.value == "waiting", suspended
    assert suspended.runs[-1].error is None
    public = await host.http.get(f"/api/v1/contexts/{context_id.root}/result")
    assert public.status_code == 200, public.text
    assert public.json()["status"] == "pending"


async def _dashboard_source_runtime(host: LaneHost, context_id: ContextId) -> str:
    """What the Dashboard shows for the Agent's file subscription's source."""

    response = await host.http.get(f"/ui-api/v1/contexts/{context_id.root}/events")
    assert response.status_code == 200, response.text
    (shown,) = (
        item
        for item in response.json()
        if item["origin"] == "agent"
        and item["action"].get("text") == "the inbox changed"
    )
    return str(shown["source_runtime"])
