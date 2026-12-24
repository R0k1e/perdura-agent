"""A closed Context's timer stays pending and fires nothing.

Closing stops the observers of a Context: its subscription stays active and
its next schedule stays pending, so a reopened Context goes on with them, but
nothing fires while it is closed and no inference starts.
"""

from __future__ import annotations

import time
from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.scheduling.models import SchedulePhase
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_SUBSCRIBE = "await events.subscribe(source=events.source.timer.every(2.0))"


def _timer(state: ContextState) -> tuple[int, str] | None:
    """The fire count and status of the Agent's timer, once it subscribed."""

    records = [
        record
        for record in state.events.subscriptions
        if record.subscription.origin.value == "agent"
    ]
    if not records:
        return None
    (record,) = records
    return record.fire_count, record.status.value


def _fired(state: ContextState) -> bool:
    timer = _timer(state)
    return timer is not None and timer[0] >= 1


def _pending(state: ContextState) -> tuple[float, ...]:
    return tuple(
        float(schedule.due_at)
        for schedule in state.schedules.schedules
        if schedule.phase is SchedulePhase.PENDING
    )


async def test_a_closed_context_fires_no_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (execute_python_turn("Subscribe.", _SUBSCRIBE), *["Noted."] * 20),
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep time",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("timer"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _fired(state) and parked(state),
                what="the timer to fire once",
            )
            lifecycle = await host.http.get(f"/api/v1/workspaces/{context}/lifecycle")
            assert lifecycle.status_code == 200, lifecycle.text
            archived = await host.http.post(
                f"/api/v1/workspaces/{context}:archive",
                json={"expected_revision": int(lifecycle.json()["revision"])},
                headers=headers("archive-timer", "archive-timer"),
            )
            assert archived.status_code == 200, archived.text
            closed = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: state.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the Context to close",
            )
            asked = inference.request_count
            (due,) = _pending(closed)
            # Past the next due time and one more interval.
            await anyio.sleep(max(0.0, due - time.time()) + 2.5)
            after = await server.services.runtime.context_snapshot(
                closed.record.context_id
            )

    assert after.record.lifecycle is ContextLifecycle.CLOSED
    fired = _timer(closed)
    assert fired is not None
    assert _timer(after) == (fired[0], "active")
    assert _pending(after) == (due,)
    assert inference.request_count == asked
