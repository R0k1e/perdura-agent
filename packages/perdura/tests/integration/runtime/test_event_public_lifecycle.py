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
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.source_delays import record_source_delays, tell_every_outage
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import EventSubscriptionStatus, SubscriptionId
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
from perdura.infra.runtime.native_notification import (
    NativeNotificationRoot,
    NativeNotifications,
)
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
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

_SCHEDULE_AND_REFUSE = code_tool_turn(
    "Registering future timers, then refusing an impossible cron.",
    """subscription = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=2),
    name="Morning check",
)
cron_subscription = await events.subscribe(
    source=events.source.timer.cron(
        "30 4 * * *", timezone_name="Asia/Tokyo", max_fires=1
    ),
)
try:
    await events.subscribe(
        source=events.source.timer.cron(
            "0 0 30 2 *", timezone_name="UTC", max_fires=1
        ),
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
        "45 4 * * *", timezone_name="Asia/Tokyo", max_fires=1
    ),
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
await valid_subscription.unsubscribe()
cancelled_again = await cancelled_item.cancel()
report["cancelled_again_subscriptions"] = cancelled_again["active_subscriptions"]

import json
from pathlib import Path
(Path(me.agentdir) / "schedule-report.json").write_text(json.dumps(report), encoding="utf-8")
True""",
)

_NEAR_TERM_TIMER = code_tool_turn(
    "Register a near-term timer and end current work.",
    """import time
await events.subscribe(
    source=events.source.timer.at(time.time() + 0.5),
    name="race fire",
)
# A later timer keeps the workspace from being reclaimed before the pause.
await events.subscribe(
    source=events.source.timer.at(time.time() + 3600),
    name="later fire",
)""",
)

# The fire delivers its message to the Context, and this turn ends the work it
# starts.
_RETURN_AFTER_RACE_FIRE = "The near-term timer woke the Context."

_TIMER_FAMILY = code_tool_turn(
    "Registering Context timers that outlive current work.",
    """import time

absolute = await events.subscribe(
    source=events.source.timer.at(time.time() + 2.0),
    name="absolute fire",
)
bounded = await events.subscribe(
    source=events.source.timer.every(1.0, max_fires=2),
    name="bounded fire",
)
cancelled_interval = await events.subscribe(
    source=events.source.timer.every(2.0, max_fires=10),
    name="cancelled_interval fire",
)
outliving = await events.subscribe(
    source=events.source.timer.every(3.0, max_fires=10),
    name="fire after the registering execution settles",
)
True""",
)

_NAMED_MINUTE_CRON = code_tool_turn(
    "Waiting for the exact instant named by a UTC cron expression.",
    """subscription = await events.subscribe(
    source=events.source.timer.cron(
        "* * * * *", timezone_name="UTC", max_fires=1
    ),
    name="named minute cron",
)""",
)

_RETURN_AFTER_CRON = "The named-minute cron woke the Context."

_NO_FILE_EVENT = code_tool_turn(
    "Ending current work without a file Event source.",
    "True",
)

_WATCH_AND_RETURN = code_tool_turn(
    "Register a Context-owned file subscription and end current work.",
    """subscription = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    name="the inbox changed",
)
True""",
)

_WATCH_AND_COMPUTE = code_tool_turn(
    "Register a file subscription and compute until the watcher is observed.",
    """import asyncio
from pathlib import Path
subscription = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    name="the inbox changed",
)
released = Path(me.agentdir) / "step_released.marker"
while not released.exists():
    await asyncio.sleep(0.01)""",
)

_ACKNOWLEDGE_SOURCE = "Noted the state of file events."

pytestmark = pytest.mark.no_dashboard_release_input


async def _create_context(host: LaneHost, instructions: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=instructions,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=[],
            ),
        ),
        idempotency_key=IdempotencyKey(instructions.replace(" ", "-")),
    )
    assert isinstance(created, Success), created
    return ContextId(created.unwrap().context_id)


async def _finish_current_work(host: LaneHost, context_id: ContextId) -> None:
    completed = await wait_for_context_completion(host.sdk, context_id)
    assert isinstance(completed, Success), completed
    report = completed.unwrap()
    assert report.state.status.value == "idle", report
    assert report.error is None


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
        _recorded_name(event) or event.source.cron_expr: event
        for event in listed.unwrap().root
        if event.origin.value == "agent" and event.action is None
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
    """The input Message of each Inference admitted for one Context, in order."""

    connection = sqlite3.connect(
        str(context_store_path(instance_root, RuntimeContextId(context_id)))
    )
    try:
        rows = connection.execute(
            "SELECT data_json FROM message_log WHERE name = 'inference.admitted' "
            "ORDER BY seq"
        ).fetchall()
    finally:
        connection.close()
    return tuple(
        str(json.loads(decode_payload_bytes(data))["origin"]["input_message_id"])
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


def _inferences(state: ContextView) -> list[InferenceAdmission]:
    """The Context's admitted inferences, oldest first."""

    return sorted(
        (item for item in state.inferences if item.lifecycle is not None),
        key=lambda item: float(item.admitted_at),
    )


def _succeeded(admission: InferenceAdmission) -> bool:
    return (
        admission.lifecycle is not None
        and admission.lifecycle.phase is InferencePhase.SUCCEEDED
    )


def _last_fire_was_answered(state: ContextView, name: str) -> bool:
    return any(
        event.subscription.name == name
        and (firing := state.last_firing(event.subscription.subscription_id))
        is not None
        and any(
            admission.origin.input_message_id == firing and _succeeded(admission)
            for admission in _inferences(state)
        )
        for event in state.subscriptions
    )


@pytest.mark.anyio
async def test_the_public_schedule_is_read_from_the_exact_context_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "public-event-schedule"
    async with scripted_inference(
        store_root, monkeypatch, (_SCHEDULE_AND_REFUSE, "The schedule is registered.")
    ):
        async with open_lane_host(store_root) as host:
            context_id = await _create_context(host, "register future Context timers")
            await _finish_current_work(host, context_id)
            by_text = await _events(host.sdk, context_id)
            event = by_text["Morning check"]
            cron = by_text["30 4 * * *"]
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
            # A recurring timer needs no ceiling; a ceiling below one is refused.
            assert report["refused_bounds"] == [False, True, True] * 2
            assert report["state_has_subscriptions"] is False
            expected_ids = {row.event_id for row in by_text.values()}
            runtime_ids = set(report["runtime_ids"])
            all_events = (await host.sdk.events.list_events(context_id)).unwrap().root
            (instructions,) = (
                item for item in all_events if item.origin.value == "runtime"
            )
            assert instructions.source.kind.value == "file"
            assert instructions.source.paths == ["AGENTS.md"]
            assert runtime_ids == {instructions.event_id}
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
            valid = by_text["45 4 * * *"]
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
            named = by_text["Morning check"]
            unnamed = by_text["30 4 * * *"]
            assert _recorded_name(named) == "Morning check"
            assert _recorded_name(unnamed) is None
            assert _recorded_name(by_text["45 4 * * *"]) is None
            assert named.action is None
            assert unnamed.action is None
            named_id = named.event_id
            named_next = named.next_fire_at
            named_source = named.source.model_dump(mode="json")
            unnamed_next = unnamed.next_fire_at
            await _assert_dashboard_subscription_names(
                host, context_id, named_id, named_next, named_source
            )
        async with open_lane_host(store_root) as reopened:
            retained = await _events(reopened.sdk, context_id)
            reloaded = retained["Morning check"]
            reloaded_unnamed = retained["30 4 * * *"]
            assert _recorded_name(reloaded) == "Morning check"
            assert _recorded_name(reloaded_unnamed) is None
            assert _recorded_name(retained["45 4 * * *"]) is None
            assert reloaded.event_id == named_id
            assert reloaded.next_fire_at == named_next
            assert reloaded.source.model_dump(mode="json") == named_source
            assert reloaded.action is None
            assert reloaded_unnamed.next_fire_at == unnamed_next
            assert reloaded_unnamed.source.timezone_name == "Asia/Tokyo"
            assert reloaded_unnamed.action is None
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
        assert item.get("action") is None
        source = item.get("source")
        assert isinstance(source, dict)
        label = item.get("name") or source.get("cron_expr")
        if isinstance(label, str):
            shown[label] = item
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
    named = shown["Morning check"]
    unnamed = shown["30 4 * * *"]
    assert named["name"] == "Morning check"
    assert named["event_id"] == named_id
    assert named["next_fire_at"] == named_next
    assert named["status"] == "active"
    source = named["source"]
    assert named["action"] is None
    assert named["notify"] == "on_failure"
    assert isinstance(source, dict)
    assert source["kind"] == "timer"
    assert source["schedule"] == "every"
    assert source["seconds"] == named_source["seconds"]
    assert unnamed["name"] is None
    assert unnamed["status"] == "active"
    unnamed_source = unnamed["source"]
    assert isinstance(unnamed_source, dict)
    assert unnamed["action"] is None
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
        root,
        monkeypatch,
        (_NAMED_MINUTE_CRON, "Waiting for the cron.", _RETURN_AFTER_CRON),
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
                        event.subscription.name == "named minute cron"
                        for event in state.subscriptions
                    ),
                    what="the named-minute cron subscription to be recorded",
                )
                scheduled = (await _events(host.sdk, context_id))["named minute cron"]
                assert scheduled.next_fire_at is not None
                await advance_to(scheduled.next_fire_at)
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context_id.root,
                    predicate=lambda state: _last_fire_was_answered(
                        state, "named minute cron"
                    ),
                    what="the named-minute cron to fire and its inference to settle",
                )
                await _finish_current_work(host, context_id)
            event = (await _events(host.sdk, context_id))["named minute cron"]
            (fired,) = await _activity(host.sdk, context_id, event.event_id)
            assert fired.root.event_id == event.event_id
            assert fired.root.execution.kind.value == "wake"
            assert fired.root.execution.owner_context_id == context_id.root
            assert fired.root.outcome is None
            assert fired.root.occurred_at % 60.0 <= 10.0
            assert event.status.value == "exhausted"
    assert inference.request_count == 3


@pytest.mark.anyio
async def test_pause_commits_the_control_revision_observed_before_a_timer_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "pause-after-timer-fire"
    now = OccurredAt(time())
    changed = anyio.Event()

    async def wait_until(_clock: SystemScheduleClock, due_at: OccurredAt) -> None:
        while due_at > now:
            await changed.wait()

    monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
    monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _runtime: now)
    async with scripted_inference(
        root,
        monkeypatch,
        (_NEAR_TERM_TIMER, "Waiting for the timer.", _RETURN_AFTER_RACE_FIRE),
    ) as inference:
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "pause after a timer fire advances work"
            )
            # Keep the real scheduler at the known instant until the initial
            # inference settles and the pause's control revision is observed.
            first = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda snapshot: bool(snapshot.inference_facts)
                and snapshot.inference_facts[0].phase is RunPhase.SUCCEEDED,
                what="the inference that registered the timer to end",
            )
            assert first.inference_facts[0].error is None
            state = await host.http.get(f"/api/v1/contexts/{context_id.root}/state")
            assert state.status_code == 200, state.text
            observed = state.json()["control_revision"]
            target = (await _events(host.sdk, context_id))["race fire"]
            assert target.fire_count == 0 and target.next_fire_at is not None
            now = OccurredAt(target.next_fire_at)
            previous = changed
            changed = anyio.Event()
            previous.set()
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda snapshot: any(
                    event.fire_count >= 1 and event.subscription.name == "race fire"
                    for event in snapshot.subscriptions
                ),
                what="the timer to fire after the pause observation",
            )
            # The fire admits a new inference before the pause.
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda snapshot: inference.request_count == 3
                and tuple(fact.phase.value for fact in snapshot.inference_facts)
                == ("succeeded", "succeeded")
                and _last_fire_was_answered(snapshot, "race fire"),
                what="the turn the timer fire delivered to settle",
            )
            assert any(
                event.status is EventSubscriptionStatus.ACTIVE
                and event.subscription.name == "later fire"
                for event in settled.subscriptions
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
    async with scripted_inference(
        root, monkeypatch, (_TIMER_FAMILY, "The timers are registered.")
    ) as inference:
        # A timer may fire before the pause and wakes the Context then. What
        # wakes it names the subscription by its id, not by its name.
        for _ in range(1 + 2 + 10 + 10):
            inference.answer_when("event.fired", "A timer fired.")
        async with open_lane_host(root) as host:
            context_id = await _create_context(host, "record Context timer fires")
            await _finish_current_work(host, context_id)
            await _pause(host, context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: sum(
                    event.fire_count >= 2
                    for event in state.subscriptions
                    if event.subscription.name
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
                predicate=lambda state: state.subscription(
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
                item.root.execution.kind.value == "wake" for item in bounded_fires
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


def _bounded_fires(state: ContextView) -> int:
    return max(
        (
            event.fire_count
            for event in state.subscriptions
            if event.subscription.name == "bounded restart"
        ),
        default=0,
    )


def _each_firing_parked(state: ContextView) -> bool:
    """The registering inference and one inference per firing have settled."""

    inferences = _inferences(state)
    return len(inferences) == 1 + _bounded_fires(state) and all(
        _succeeded(admission) for admission in inferences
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

    register = code_tool_turn(
        "Register a three-fire timer.",
        """await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=3),
    name="bounded restart",
)""",
    )
    park = "Waiting for the next bounded firing."
    finish = "All three firings arrived."
    async with scripted_inference(
        root, monkeypatch, (register, park, park, park, finish)
    ):
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "resume a partially consumed timer"
            )
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: bool(state.subscriptions)
                and _each_firing_parked(state),
                what="the registering inference to settle with its timer",
            )
            await fire_next(host, context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id.root,
                predicate=lambda state: _bounded_fires(state) == 1
                and _each_firing_parked(state),
                what="the first firing and its inference to settle",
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
                what="the second firing and its inference to settle",
            )
            await fire_next(reopened, context_id)
            finished = await wait_for_context_state(
                host_server_state(reopened.app),
                context_id=context_id.root,
                predicate=lambda state: _bounded_fires(state) == 3
                and _each_firing_parked(state),
                what="the remaining two firings and the Run the last one starts",
            )
            await _finish_current_work(reopened, context_id)
            assert len(_inferences(finished)) == 4
            assert len(finished.code_run_ends) == 1
            after = (await _events(reopened.sdk, context_id))["bounded restart"]
            assert after.event_id == before.event_id
            assert after.fire_count == 3
            assert after.status.value == "exhausted"
            assert after.next_fire_at is None
            activity = await _activity(reopened.sdk, context_id, after.event_id)
            assert len(activity) == 3
            assert {
                admission.origin.input_message_id
                for admission in _inferences(finished)[1:]
            } == {item.root.activity_id for item in activity}


@pytest.mark.anyio
async def test_a_file_fire_is_projected_with_its_context_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "public-event-file-fire"
    async with scripted_inference(root, monkeypatch, (_WATCH_AND_RETURN, "Watching.")):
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
                predicate=lambda state: state.subscription(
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
            assert activity.root.execution.kind.value == "wake"
            assert activity.root.execution.owner_context_id == context_id.root


@pytest.mark.anyio
async def test_a_workspace_without_an_agent_watch_watches_only_its_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    armed: set[Path] = set()
    watching = anyio.Event()

    def record(roots: tuple[NativeNotificationRoot, ...]) -> NativeNotifications:
        armed.update(root.host_path for root in roots if root.host_path is not None)
        watching.set()
        return NativeNotifications(roots)

    monkeypatch.setattr(event_source_binding, "NativeNotifications", record)
    root = tmp_path / "public-event-no-file-subscription"
    async with scripted_inference(root, monkeypatch, (_NO_FILE_EVENT, "Finished.")):
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "finish without a file Event subscription"
            )
            await _finish_current_work(host, context_id)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await watching.wait()
            (watch,) = (await host.sdk.events.list_events(context_id)).unwrap().root
            assert watch.origin.value == "runtime"
            assert watch.source.kind.value == "file"
            assert watch.source.paths == ["AGENTS.md"]
    assert armed == {context_workspace_root(root, RuntimeContextId(context_id.root))}


async def _watching_while_running(host: LaneHost, context_id: ContextId) -> None:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id.root,
        predicate=lambda view: bool(view.running_code)
        and any(
            row.subscription.name == "the inbox changed"
            for row in view.agent_subscriptions
        ),
        what="the running code to register its own watch",
    )


@pytest.mark.anyio
async def test_a_refused_file_watcher_is_stated_retried_and_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A watch quota refusal leaves the run and Event available and is not silent.

    The Context is told its file events are unavailable, the Dashboard shows
    the file subscription unavailable, the watch is retried in the background,
    and once the OS grants it the Context is told and the subscription is ready.
    """

    exhaust_quota = anyio.Event()
    refusals = 0
    quota_freed = False

    class QuotaLimited(NativeNotifications):
        async def receive(self):
            await exhaust_quota.wait()
            if not quota_freed:
                raise OSError(errno.ENOSPC, "inotify watch quota reached")
            return await super().receive()

    def quota_limited_notifications(
        roots: tuple[NativeNotificationRoot, ...],
    ) -> NativeNotifications:
        nonlocal refusals
        if exhaust_quota.is_set() and not quota_freed:
            refusals += 1
            raise OSError(
                errno.ENOSPC, "inotify watch quota reached", str(roots[0].host_path)
            )
        return QuotaLimited(roots)

    monkeypatch.setattr(
        event_source_binding, "NativeNotifications", quota_limited_notifications
    )
    tell_every_outage(monkeypatch)
    root = tmp_path / "public-event-refused-watcher"
    async with scripted_inference(
        root,
        monkeypatch,
        (_WATCH_AND_COMPUTE, "Watching.", _ACKNOWLEDGE_SOURCE, _ACKNOWLEDGE_SOURCE),
    ):
        async with open_lane_host(root) as host:
            context_id = await _create_context(
                host, "continue after a file watcher refusal"
            )
            await _watching_while_running(host, context_id)
            exhaust_quota.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                # Stated while the execution that subscribed is still running.
                while not _committed_source_facts(root, context_id.root):
                    await anyio.sleep(0.05)
            running = await view_context(
                host_server_state(host.app).services.runtime,
                RuntimeContextId(context_id.root),
            )
            assert running.running_code
            release_computing_step(
                context_shared_root(root, RuntimeContextId(context_id.root))
            )
            await _wait_for_idle_work(host, context_id, minimum_runs=1)
            event = (await _events(host.sdk, context_id))["the inbox changed"]
            assert event.status.value == "active"
            assert _committed_source_facts(root, context_id.root) == (
                "event.source_unavailable",
            )
            assert await _dashboard_source_runtime(host, context_id) == "unavailable"
            # The Agent has answered and holds nothing open but its watch: that
            # it can see nothing any more admits the next inference.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_admitted_wakes(root, context_id.root)) < 2:
                    await anyio.sleep(0.05)
            assert _admitted_wakes(root, context_id.root)[-1] == _source_fact_id(
                root, context_id.root, "event.source_unavailable"
            )
            await _wait_for_idle_work(host, context_id, minimum_runs=2)
            # Every further refusal belongs to the same episode: no retry tells
            # the Agent again or starts another inference.
            refused = refusals
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while refusals < refused + 2:
                    await anyio.sleep(0.05)
            assert _committed_source_facts(root, context_id.root) == (
                "event.source_unavailable",
            )
            assert len(_admitted_wakes(root, context_id.root)) == 2

            quota_freed = True
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_committed_source_facts(root, context_id.root)) < 2:
                    await anyio.sleep(0.05)
            assert _committed_source_facts(root, context_id.root) == (
                "event.source_unavailable",
                "event.source_restored",
            )
            assert await _dashboard_source_runtime(host, context_id) == "ready"
            # The restored fact reaches the now idle Context and admits an
            # inference of its own.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_admitted_wakes(root, context_id.root)) < 3:
                    await anyio.sleep(0.05)
            assert _admitted_wakes(root, context_id.root)[-1] == _source_fact_id(
                root, context_id.root, "event.source_restored"
            )
            await _wait_for_idle_work(host, context_id, minimum_runs=3)
            assert len(_admitted_wakes(root, context_id.root)) == 3


@pytest.mark.anyio
async def test_a_watch_that_fails_again_and_again_waits_longer_each_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A watch that starts and fails at once does not start its delay afresh."""

    delays = record_source_delays(monkeypatch, seconds=0.2)
    started = 0
    fail_watch = anyio.Event()

    class FailingNotifications(NativeNotifications):
        async def receive(self):
            nonlocal started
            await fail_watch.wait()
            started += 1
            if started <= 4:
                raise OSError(errno.ENOSPC, "the running watcher failed")
            return await super().receive()

    monkeypatch.setattr(
        event_source_binding, "NativeNotifications", FailingNotifications
    )
    root = tmp_path / "public-event-failing-watch"
    async with scripted_inference(
        root, monkeypatch, (_WATCH_AND_COMPUTE, *[_ACKNOWLEDGE_SOURCE] * 9)
    ):
        async with open_lane_host(root) as host:
            context_id = await _create_context(host, "keep watching the inbox")
            await _watching_while_running(host, context_id)
            fail_watch.set()
            release_computing_step(
                context_shared_root(root, RuntimeContextId(context_id.root))
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while len(_committed_source_facts(root, context_id.root)) < 8:
                    await anyio.sleep(0.05)
            await _wait_for_idle_work(host, context_id, minimum_runs=2)
            assert (
                _committed_source_facts(root, context_id.root)
                == ("event.source_unavailable", "event.source_restored") * 4
            )
            assert delays.asked == [1, 2, 3, 4]


async def _wait_for_idle_work(
    host: LaneHost, context_id: ContextId, *, minimum_runs: int
) -> None:
    idle = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id.root,
        predicate=lambda state: len(state.inference_facts) >= minimum_runs
        and state.inference_facts[-1].phase in {RunPhase.SUCCEEDED, RunPhase.FAILED},
        what="the inference to settle after observing its source state",
    )
    assert idle.inference_facts[-1].phase is RunPhase.SUCCEEDED, idle
    assert idle.inference_facts[-1].error is None


async def _dashboard_source_runtime(host: LaneHost, context_id: ContextId) -> str:
    """What the Dashboard shows for the Agent's file subscription's source."""

    response = await host.http.get(f"/ui-api/v1/contexts/{context_id.root}/events")
    assert response.status_code == 200, response.text
    (shown,) = (
        item
        for item in response.json()
        if item["origin"] == "agent" and item.get("name") == "the inbox changed"
    )
    return str(shown["source_runtime"])
