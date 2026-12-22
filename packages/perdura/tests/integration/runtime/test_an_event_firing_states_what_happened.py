"""A native inference sees the committed facts that woke it."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_input_facts
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.abi.plugin.events import (
    FileEventSource,
    FileEventValue,
    TimerEventSource,
    TimerEventValue,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.models import EventFired
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.events"),
    pytest.mark.xdist_group("an-event-firing-states-what-happened"),
]

_OBSERVATION_KEY = "an-event-firing-states-what-happened"

_WATCH_AND_WRITE = code_tool_turn(
    "Watch an inbox and write a file into it.",
    """from pathlib import Path
workdir = Path(me.workspace)
(workdir / "inbox").mkdir(parents=True, exist_ok=True)
watch = await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
)
(workdir / "inbox" / "hit.txt").write_text("a match\\n", encoding="utf-8")""",
)

_ARM_TIMER = code_tool_turn(
    "Arm one relative timer after the file arrives.",
    """timer = await events.subscribe(source=events.source.timer.after(0.5))""",
)


async def _both_firings(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _WATCH_AND_WRITE,
            "The watch is ready.",
            _ARM_TIMER,
            "The timer is ready.",
            "The timer fired.",
        ),
    ) as inference:
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Watch an inbox, then arm a timer and read each firing.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("native-event-owner"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda current: any(
                    note.text == "The timer fired." for note in current.code_runs.notes
                ),
                what="the inference woken by the timer to finish",
            )
            assert len(state.code_runs.settled) == 2
            assert all(
                settled.outcome is CodeRunOutcome.SUCCEEDED
                for settled in state.code_runs.settled
            )
            assert inference.request_count == 5
            file, continued, timer = native_input_facts(
                inference, kinds={"event.fired"}
            )
            assert file == continued
            file_fired = EventFired.model_validate(file["body"])
            timer_fired = EventFired.model_validate(timer["body"])
            (watch_id,) = [
                record.subscription.subscription_id
                for record in state.events.subscriptions
                if isinstance(record.subscription.source, FileEventSource)
            ]
            (timer_id,) = [
                record.subscription.subscription_id
                for record in state.events.subscriptions
                if isinstance(record.subscription.source, TimerEventSource)
            ]
            assert file_fired.subscription_id == watch_id
            assert timer_fired.subscription_id == timer_id
            return {
                "file": file_fired.model_dump(mode="json"),
                "timer": timer_fired.model_dump(mode="json"),
            }


async def _sole_firing(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> EventFired:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _both_firings(attempt_root, monkeypatch),
    )
    return EventFired.model_validate(observation[source])


@pytest.mark.anyio
async def test_a_file_firing_states_its_path_and_change_to_its_owner(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = await _sole_firing(module_temp_root, monkeypatch, "file")
    assert fired.action is None
    assert isinstance(fired.source, FileEventValue)
    assert fired.source.path == "inbox/hit.txt"
    assert fired.source.change.value == "created"
    assert fired.source.occurred_at > 0


@pytest.mark.anyio
async def test_a_timer_firing_states_its_schedule_facts_to_its_owner(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fired = await _sole_firing(module_temp_root, monkeypatch, "timer")
    assert fired.action is None
    assert isinstance(fired.source, TimerEventValue)
    assert fired.source.fire_ordinal == 1
    assert fired.source.fired_at > 0
    assert fired.last_firing
