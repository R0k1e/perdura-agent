"""A bounded timer stays visible while its Context parks between deliveries.

An initial no-effect Step observes the unchanged empty subscription set. The
Context then subscribes to a bounded interval timer, whose action posts a message
to its own inbox, and parks with ``suspend()`` after each timer delivery.

Everything runs through the public HTTP boundary against a scripted
chat-completions endpoint that answers by what the request carries.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    STEP_REPORT_FILE_PREFIX,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.plugin.events import (
    FireEventTimer,
    SubscriptionId,
    TimerEverySource,
)
from perdura.app.schedule_executor import ScheduleRuntime
from perdura.contracts.dashboard.steps import (
    DashboardStateSegmentForm,
    DashboardWakeCategory,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    SchedulePurpose,
    ScheduleRecord,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import MUTATING_RUN_PHASES
from perdura.primitive.identities import ContextId as ContextIdentity
from perdura.primitive.identities import MessageId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

_TIMER_FIRES = 4
# Product interval. The park gate separates fires; this gap is not a barrier.
# Reconcile catch-up would otherwise deliver every already-due fire in one Step.
_TIMER_INTERVAL_SECONDS = 4.0
# Far above the Steps this scenario needs; reaching it is a loop.
_RESPONSE_CAP = 40

_FIRED_MARKER = "name=event.fired"

_OBSERVE_EMPTY_PROGRAM = execute_python_turn(
    "Observe the current subscriptions without changing them.", "pass"
)

_REGISTER_TIMER_PROGRAM = execute_python_turn(
    "Registering a bounded timer and parking until it fires.",
    f"""poll_timer = await events.subscribe(
    source=events.source.timer.every({_TIMER_INTERVAL_SECONDS}, max_fires={_TIMER_FIRES}),
    action=events.action.msg(text="poll tick"),
)
timer_observations = []
await suspend()""",
)

# KEEP: named_wake — each park is await suspend(); the next Provider turn is a new Step.
_PARK_PROGRAM = execute_python_turn(
    "Nothing new yet, recording the subscription and parking again.",
    """timer_observations.append(await poll_timer.state())
import json
from pathlib import Path
"""
    + f'(Path(me.agentdir) / f"{STEP_REPORT_FILE_PREFIX}{{me.step}}.json")'
    + '.write_text(json.dumps({"observations": timer_observations}), encoding="utf-8")\n'
    + "await suspend()",
)

# KEEP: named_wake — the return follows timer fires that woke a parked suspend().
_RETURN_PROGRAM = execute_python_turn(
    "Every tick has arrived, returning.",
    'return "all ticks seen"',
)


def _last_message_text(payload: object) -> str:
    assert isinstance(payload, dict), payload
    messages = payload.get("messages")
    assert isinstance(messages, list) and messages, payload
    last = messages[-1]
    assert isinstance(last, dict), last
    return str(last.get("content"))


def _subscriptions(text: str) -> tuple[str, ...]:
    """Read subscription rows from the rendered section when it is present."""

    _, separator, tail = text.partition("[Subscriptions]\n")
    if not separator:
        return ()
    body = tail.split("\n\n[", 1)[0]
    return tuple(
        line.removeprefix("# ")
        for line in body.splitlines()
        if line.startswith("# ") and ": " in line
    )


class _SuspendLoopServer(QueuedInferenceServer):
    """Parks after every Step until every timer fire has been delivered."""

    def __init__(self) -> None:
        super().__init__(())
        self.served = 0
        self.fires_delivered = 0
        self._registered = False

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        if self.served >= _RESPONSE_CAP:
            return None
        self.served += 1
        text = _last_message_text(request.payload)
        self.fires_delivered += text.count(_FIRED_MARKER)
        if self.served == 1:
            return _OBSERVE_EMPTY_PROGRAM
        if not self._registered:
            self._registered = True
            return _REGISTER_TIMER_PROGRAM
        if self.fires_delivered >= _TIMER_FIRES:
            return _RETURN_PROGRAM
        return _PARK_PROGRAM


def _gated_timer_subscription(
    state: ContextState, schedule: ScheduleRecord
) -> SubscriptionId | None:
    """The subscription this test's own interval timer fires, if this is it."""

    if schedule.purpose is not SchedulePurpose.EVENT_TIMER:
        return None
    target = schedule.target
    if not isinstance(target, EventTimerTarget):
        return None
    record = state.events.get(target.subscription_id)
    if record is None:
        return None
    source = record.subscription.source
    if not isinstance(source, TimerEverySource):
        return None
    if source.seconds != _TIMER_INTERVAL_SECONDS or source.max_fires != _TIMER_FIRES:
        return None
    return target.subscription_id


def _run_is_parked(state: ContextState) -> bool:
    """The latest Run is waiting, and nothing is still executing a Step."""

    if not state.runs or state.has_active_step():
        return False
    busy = MUTATING_RUN_PHASES | {RunPhase.QUEUED}
    if any(run.phase in busy for run in state.runs):
        return False
    return state.runs[-1].phase is RunPhase.WAITING


def _subscription_fire_is_outstanding(
    state: ContextState, subscription_id: SubscriptionId
) -> bool:
    """Whether this subscription still has a fire the Run has not consumed.

    A parked Run keeps a stale pending copy of a message a later Run already
    consumed. Counting every pending delivery would wait forever. A committed
    fire whose delivery is not in the inbox yet is outstanding too: its
    fire_count is ahead of the consumed message ids.
    """

    consumed: set[MessageId] = set()
    seen: set[MessageId] = set()
    for delivery in state.inbox.deliveries:
        frame = state.inbox.frame(delivery.message_id)
        if frame.meta.name != EVENT_FIRED:
            continue
        fired = EventFired.model_validate(frame.payload)
        if fired.subscription_id != subscription_id:
            continue
        seen.add(delivery.message_id)
        if delivery.phase is RunInboxDeliveryPhase.CONSUMED:
            consumed.add(delivery.message_id)
    record = state.events.require(subscription_id)
    return bool(seen - consumed) or record.fire_count > len(consumed)


async def _await_parked_consumption(
    runtime: ScheduleRuntime,
    context_id: ContextIdentity,
    subscription_id: SubscriptionId,
) -> None:
    """Wait until this Context is parked and the previous fire was consumed.

    Subscribe before the first snapshot so a commit that lands during the check
    is still observed. There is no poll. A runtime without subscribe fails the
    test instead of sleeping.
    """

    try:
        subscribe = runtime.subscribe
    except AttributeError as error:
        raise RuntimeError(
            "timer park gate requires runtime.subscribe; refusing to poll"
        ) from error
    subscription = subscribe(context_id)
    try:
        while True:
            state = await runtime.snapshot(context_id)
            if _run_is_parked(state) and not _subscription_fire_is_outstanding(
                state, subscription_id
            ):
                return
            await subscription.receive()
    finally:
        await subscription.aclose()


class _TimerFireParkGate:
    """Hold this Context's real timer fire until the previous one was consumed.

    The wait runs on the schedule task before the original fire submits, so it
    does not hold the admission lock or the actor mailbox the Run needs.
    """

    def __init__(self) -> None:
        self.context_id: ContextIdentity | None = None
        self.runtime: ScheduleRuntime | None = None
        self.runtime_ready = anyio.Event()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        gate = self
        original = ContextHostRuntime.submit

        async def fire_after_park(runtime, context_id, command, **arguments):
            if gate.runtime is None:
                gate.runtime = runtime
                gate.runtime_ready.set()
            if isinstance(command.data, FireEventTimer):
                state = await runtime.snapshot(context_id)
                schedule = state.schedules.require(command.data.schedule_id)
                subscription_id = _gated_timer_subscription(state, schedule)
                if (
                    gate.context_id is not None
                    and str(context_id) == str(gate.context_id)
                    and subscription_id is not None
                ):
                    await _await_parked_consumption(
                        runtime, context_id, subscription_id
                    )
            return await original(runtime, context_id, command, **arguments)

        monkeypatch.setattr(ContextHostRuntime, "submit", fire_after_park)


async def _await_committed_goal(
    gate: _TimerFireParkGate, context_id: ContextIdentity
) -> None:
    """Wait until this Context's goal is committed.

    ``completion(wait_for_result=True)`` is the 60s operation deadline. Five
    Steps and four fires are not one operation. The Host log subscription is
    the stop; it does not poll, sleep, or hold the admission lock.
    """

    await gate.runtime_ready.wait()
    runtime = gate.runtime
    if runtime is None:
        raise RuntimeError("timer goal wait has no runtime")
    try:
        subscribe = runtime.subscribe
    except AttributeError as error:
        raise RuntimeError(
            "timer goal wait requires runtime.subscribe; refusing to poll"
        ) from error
    subscription = subscribe(context_id)
    try:
        while True:
            state = await runtime.snapshot(context_id)
            if state.record.goal_outcome is not None:
                return
            await subscription.receive()
    finally:
        await subscription.aclose()


@pytest.mark.anyio
async def test_a_fired_timer_wakes_each_parked_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The interval is not a barrier. Hold each real fire of this Context's
    # timer until the previous one was consumed and the Run is parked again.
    gate = _TimerFireParkGate()
    gate.install(monkeypatch)
    store_root = tmp_path / "instance"
    with _SuspendLoopServer() as server:
        await configure_local_provider(store_root, server.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                started_result = await client.contexts.create(
                    ContextCreateRequest(
                        goal="poll a timer and park between its ticks",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:suspend-loop-timer"),
                )
                assert isinstance(started_result, Success), started_result
                started = started_result.unwrap()
                gate.context_id = ContextIdentity(started.context_id)
                await _await_committed_goal(gate, gate.context_id)
                result = await client.contexts.completion(
                    ContextId(started.context_id), wait_for_result=False
                )
                assert isinstance(result, Success), result
                run = result.unwrap()
                listed = await client.events.list_events(ContextId(started.context_id))
                assert isinstance(listed, Success), listed
                event = next(
                    item
                    for item in listed.unwrap().root
                    if item.origin.value == "agent"
                )
            steps = await read_test_context_steps(
                store_root, ContextIdentity(started.context_id)
            )

            observed = [
                (
                    step.step_seq,
                    step.mode.value,
                    step.status,
                    None
                    if step.wake_trigger is None
                    else tuple(
                        category.value for category in step.wake_trigger.categories
                    ),
                )
                for step in steps
            ]
            assert run.status is ContextGoalStatus.RETURNED, (run.error, observed)
            normal_steps = [step for step in steps if step.mode is StepMode.NORMAL]
            woken_steps = normal_steps[2:]
            assert woken_steps, observed
            for step in woken_steps:
                assert step.wake_trigger is not None, observed
                assert step.wake_trigger.categories == (DashboardWakeCategory.EVENT,), (
                    observed
                )
            assert server.fires_delivered == _TIMER_FIRES, observed
            # One deliberate no-effect Step, registration, then one per fire.
            assert len(normal_steps) == _TIMER_FIRES + 2, observed
            subscriptions = [
                _subscriptions(_last_message_text(payload))
                for payload in server.received_payloads
            ]
            assert len(subscriptions) == len(normal_steps)
            assert subscriptions[0] == subscriptions[1] == ()
            unchanged = await read_test_context_step_context(
                store_root, ContextIdentity(started.context_id), normal_steps[1].step_id
            )
            assert unchanged.state_form is DashboardStateSegmentForm.CHANGES
            assert subscriptions[-1] == ()
            live = subscriptions[2:-1]
            assert all(len(rows) == 1 for rows in live)
            # The rendered subscription names the live binding; identity and
            # schedule remain observable through the public Event read above.
            assert all(row.startswith("poll_timer:") for rows in live for row in rows)
            assert len(set(rows[0] for rows in live)) == _TIMER_FIRES - 1
            report = await read_written_json_object(
                store_root,
                ContextIdentity(started.context_id),
                context="timer state at each wake",
                step_index=normal_steps[-2].step_seq,
            )
            states = report["observations"]
            assert isinstance(states, list)
            assert [row["fire_count"] for row in states] == list(range(1, _TIMER_FIRES))
            assert [row["status"] for row in states] == ["active"] * (_TIMER_FIRES - 1)
            assert all(
                row["source"] == event.source.model_dump(mode="json") for row in states
            )
            assert event.source.max_fires == _TIMER_FIRES
            assert event.source.seconds == _TIMER_INTERVAL_SECONDS
            assert event.fire_count == _TIMER_FIRES
            assert event.status.value == "exhausted"
            assert event.next_fire_at is None


pytestmark = pytest.mark.contract_family("runtime.events")
