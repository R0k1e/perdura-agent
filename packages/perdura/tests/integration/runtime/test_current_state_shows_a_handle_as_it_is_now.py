"""The current state an inference reads shows each Handle as it is now.

Code binds a timer subscription and ends. The timer then fires once, and the
inference it wakes reads the Handle with that firing counted.
"""

import re
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import OccurredAt
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]


class _HeldClock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = OccurredAt(time())
        self._changed = anyio.Event()
        clock = self

        async def wait_until(_clock: SystemScheduleClock, _due_at: OccurredAt) -> None:
            await clock._changed.wait()

        monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
        monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _: clock.now)

    def move_to(self, instant: float) -> None:
        self.now = OccurredAt(instant)
        previous, self._changed = self._changed, anyio.Event()
        previous.set()


def _handle_lines(payload: object) -> list[str]:
    assert isinstance(payload, dict)
    text = str(payload["messages"][-1]["content"])
    _, separator, tail = text.partition("[Current state]\n")
    assert separator, text
    # A one-line entry leads with its id; the row follows it.
    rows = (
        re.sub(r"^\[[^\]]+\] ", "", line)
        for line in tail.split("\n\n[", 1)[0].splitlines()
    )
    return [row for row in rows if row.startswith("poll_timer: ")]


async def test_a_wake_reads_the_firing_of_a_timer_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _HeldClock(monkeypatch)
    store_root = tmp_path / "instance"
    turns = (
        code_tool_turn(
            "Register the timer.",
            "poll_timer = await events.subscribe(\n"
            "    source=events.source.timer.every(4.0, max_fires=1),\n"
            ")",
        ),
        "The timer is ready.",
        "The timer fired.",
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            server = host_server_state(host.app)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Watch one timer.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("handle-as-it-is-now"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)

            def ended(note: str):
                return lambda state: any(
                    item.text == note for item in state.code_runs.notes
                )

            state: ContextState = await wait_for_context_state(
                server,
                context_id=context,
                predicate=ended("The timer is ready."),
                what="the timer to be registered",
            )
            (pending,) = state.schedules.pending()
            clock.move_to(float(pending.due_at))
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=ended("The timer fired."),
                what="the firing to wake the Agent",
            )
            (line,) = _handle_lines(inference.received_payloads[-1])
            assert "status=exhausted fire_count=1 " in line, line
