"""The snapshot and updates list active subscriptions from Context rows,
and firing timers never mutate the cached prompt prefix before the last block.
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference, shown_state

pytestmark = pytest.mark.anyio


def _prompt_parts(payload: object) -> tuple[str, str, str, str]:
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    assert len(messages) >= 3
    system = messages[0]["content"]
    cached_prefix = messages[1]["content"]
    tail = "".join(m["content"] for m in messages[2:-1])
    assert isinstance(system, str)
    assert isinstance(cached_prefix, str)
    return system, cached_prefix, tail, shown_state(payload)


async def test_unbound_active_subscription_appears_in_current_state_until_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribe_code = (
        "async def _register():\n"
        "    await events.subscribe(\n"
        "        events.source.timer.every(3600, max_fires=5),\n"
        '        name="hourly-check",\n'
        "    )\n"
        "await _register()\n"
        "del _register\n"
    )
    cancel_code = (
        "async def _cancel():\n"
        "    for row in await events.list_subscriptions():\n"
        '        if row["origin"] == "agent":\n'
        '            await me.get(row["subscription_id"]).unsubscribe()\n'
        "await _cancel()\n"
        "del _cancel\n"
    )
    responses = (
        code_tool_turn("Register an unbound timer subscription.", subscribe_code),
        "Subscribed.",
        "Still active.",
        code_tool_turn("Cancel the subscription.", cancel_code),
        "Cancelled.",
        "None left.",
    )
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        context_id = await permitted_workspace_context(host)
        await converse(host, context_id, "Set up the hourly check.")
        await converse(host, context_id, "Inspect active subscriptions.")
        runtime = host_server_state(host.app).services.runtime
        before = await view_context(runtime, context_id)
        await converse(host, context_id, "Stop the hourly check.")
        await converse(host, context_id, "Confirm it is gone.")
        after = await view_context(runtime, context_id)
        (watch,) = [
            row for row in before.subscriptions if row not in before.agent_subscriptions
        ]
        assert not watch.cancelled
        assert not after.subscription(watch.subscription.subscription_id).cancelled
        payloads = list(inference.received_payloads)

    _, _, _, while_active = _prompt_parts(payloads[2])
    assert "[handle:" not in while_active
    match = re.search(r"\[sub:([^\]]+)\]\s+(.*hourly-check.*)", while_active)
    assert match is not None, while_active
    sub_id, line = match.groups()
    assert sub_id in line
    assert "hourly-check" in line
    assert "timer every 3600s" in line
    assert "0/5 fired" in line
    assert "next " in line

    _, _, _, after_cancel = _prompt_parts(payloads[-1])
    assert f"[sub:{sub_id}]" not in after_cancel
    assert "hourly-check" not in after_cancel


async def test_prompt_before_current_state_stays_byte_identical_across_ten_turns_with_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subscribe_code = (
        "async def _register():\n"
        "    await events.subscribe(\n"
        "        events.source.timer.every(1, max_fires=3),\n"
        '        name="ticker",\n'
        "    )\n"
        "await _register()\n"
        "del _register\n"
    )
    responses = (
        code_tool_turn("Register a fast timer.", subscribe_code),
        "Registered.",
        *(f"Turn {index}." for index in range(2, 20)),
    )
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        context_id = await permitted_workspace_context(host)
        await converse(host, context_id, "Start the ticker.")
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: any(
                record.fire_count for record in state.subscriptions
            ),
            what="the first timer firing",
        )
        for turn in range(1, 10):
            await converse(host, context_id, f"Follow-up {turn}.")
        payloads = list(inference.received_payloads)

    # Opening requests include the snapshot and any updates.
    opening_payloads = [
        payload for payload in payloads if payload["messages"][-1]["role"] == "user"
    ]
    assert len(opening_payloads) >= 10, [len(p["messages"]) for p in payloads]
    parts = [_prompt_parts(payload) for payload in opening_payloads[:10]]
    cached_pairs = [(system, cached) for system, cached, _, _ in parts]
    tails = [tail.rstrip("\n") for _, _, tail, _ in parts]
    states = [state for _, _, _, state in parts]

    # System and [Agent]/[Standing]/[History] stay byte-identical across all 10 turns.
    assert len(set(cached_pairs)) == 1
    # The tail is strictly append-only once populated (never mutated).
    for earlier, later in itertools.pairwise(tails[1:]):
        assert later.startswith(earlier), (earlier[-200:], later[:200])
    # And the timer subscription was actually observed in [Current state] and fired.
    assert any("ticker" in state for state in states), states
    assert any(
        "1/3 fired" in state or "2/3 fired" in state or "ticker" not in states[-1]
        for state in states[1:]
    )
