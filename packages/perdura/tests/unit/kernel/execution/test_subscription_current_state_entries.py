"""Current-state subscription entries are bounded, deduplicated, and explain pauses."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.damaged_rows import damaged_store_rows
from helpers.lived_context import open_lived_context
from perdura.abi.plugin.events import (
    REGISTER_EVENT_SUBSCRIPTION,
    EventFunctionAction,
    EventSubscription,
    EventSubscriptionOrigin,
    RegisterEventSubscription,
    SubscriptionHoldReason,
    SubscriptionId,
    TimerEverySource,
)
from perdura.kernel.context.events.firing_rows import hold_subscription
from perdura.kernel.context.rows import SUBSCRIPTION
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    current_state_entries,
    subscription_entries,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt


def _register(
    owner_context_id: ContextId,
    sub_id: str,
    *,
    name: str | None = None,
    code: str | None = None,
) -> RegisterEventSubscription:
    action = (
        EventFunctionAction(name="run_job", code=code) if code is not None else None
    )
    subscription = EventSubscription(
        subscription_id=SubscriptionId(sub_id),
        owner_context_id=owner_context_id,
        source=TimerEverySource(seconds=60.0),
        filesystem_source=None,
        action=action,
        origin=EventSubscriptionOrigin.AGENT,
        name=name,
    )
    return RegisterEventSubscription(
        subscription=subscription,
        event_message_id=MessageId(f"reg-{sub_id}"),
        schedule_message_id=MessageId(f"sched-{sub_id}"),
        occurred_at=OccurredAt(100.0),
    )


@pytest.mark.anyio
async def test_subscription_entries_bound_300_subscriptions_and_state_list_call(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        for index in range(300):
            await context.happens(
                REGISTER_EVENT_SUBSCRIPTION,
                _register(
                    context.store.context_id,
                    f"event:o_{index:03d}",
                    name=f"job-{index:03d}",
                ),
            )
        entries = await context.store.read(
            lambda rows: subscription_entries(StateReading(rows))
        )
    finally:
        await context.close()

    shown = [entry for entry in entries if entry.id.startswith("sub:")]
    omitted = [entry for entry in entries if entry.id == "subscriptions:omitted"]
    assert 0 < len(shown) <= 24
    assert len(omitted) == 1
    remaining = 300 - len(shown)
    assert f"{remaining} subscriptions omitted" in omitted[0].text
    assert "events.list_subscriptions()" in omitted[0].text
    assert sum(len(entry.text) for entry in entries) < 6_000


@pytest.mark.anyio
async def test_paused_subscriptions_explain_reason_resume_and_never_duplicate(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "context.db")
    try:
        owner = context.store.context_id
        await context.happens(
            REGISTER_EVENT_SUBSCRIPTION,
            _register(owner, "event:o_fail", name="sync-fail"),
        )
        await context.happens(
            REGISTER_EVENT_SUBSCRIPTION,
            _register(owner, "event:o_unk", name="sync-unknown"),
        )
        await context.happens(
            REGISTER_EVENT_SUBSCRIPTION,
            _register(owner, "event:o_live", name="sync-live"),
        )
        await context.store.step(
            lambda tx: hold_subscription(
                tx,
                SubscriptionId("event:o_fail"),
                reason=SubscriptionHoldReason.CONSECUTIVE_FAILURES,
            )
        )
        await context.store.step(
            lambda tx: hold_subscription(
                tx,
                SubscriptionId("event:o_unk"),
                reason=SubscriptionHoldReason.OUTCOME_UNKNOWN,
            )
        )
        entries = await context.store.read(
            lambda rows: subscription_entries(StateReading(rows))
        )
    finally:
        await context.close()

    ids = [entry.id for entry in entries]
    assert len(ids) == len(set(ids)) == 3
    by_id = {entry.id: entry.text for entry in entries}

    fail_line = by_id["sub:event:o_fail"]
    assert "consecutive failures" in fail_line
    assert "resume()" in fail_line

    unk_line = by_id["sub:event:o_unk"]
    assert "unknown outcome" in unk_line
    assert "resume()" in unk_line

    assert "paused" not in by_id["sub:event:o_live"]


@pytest.mark.anyio
async def test_subscription_with_50000_char_code_action_prints_only_short_summary(
    tmp_path: Path,
) -> None:
    huge_code = "async def run_job(event):\n    x = '" + ("a" * 50_000) + "'\n"
    assert len(huge_code) > 50_000
    context = await open_lived_context(tmp_path / "context.db")
    try:
        await context.happens(
            REGISTER_EVENT_SUBSCRIPTION,
            _register(
                context.store.context_id,
                "event:o_huge",
                name="huge-action",
                code=huge_code,
            ),
        )
        entries = await context.store.read(
            lambda rows: subscription_entries(StateReading(rows))
        )
    finally:
        await context.close()

    assert len(entries) == 1
    assert len(entries[0].text) < 400
    assert "huge-action" in entries[0].text
    assert "a" * 50 not in entries[0].text


@pytest.mark.anyio
async def test_a_damaged_paused_subscription_leaves_the_others_shown(
    tmp_path: Path,
) -> None:
    path = tmp_path / "context.db"
    context = await open_lived_context(path)
    code = "async def run_job(event):\n    pass\n"
    try:
        for name in ("event:o_lost", "event:o_kept"):
            await context.happens(
                REGISTER_EVENT_SUBSCRIPTION,
                _register(context.store.context_id, name, code=code),
            )
            await context.store.step(
                lambda tx, name=name: hold_subscription(
                    tx,
                    SubscriptionId(name),
                    reason=SubscriptionHoldReason.RECORD_UNREADABLE,
                )
            )
        with damaged_store_rows(path, SUBSCRIPTION.name, keys=("event:o_lost",)):
            entries = await context.store.read(
                lambda rows: current_state_entries(StateReading(rows))
            )
    finally:
        await context.close()

    by_id = {entry.id: entry.text for entry in entries if "event:o_" in entry.text}
    assert set(by_id) == {"sub:event:o_kept", "subscription:unreadable:event:o_lost"}
    assert "damaged" in by_id["sub:event:o_kept"]
    assert "resume()" in by_id["sub:event:o_kept"]
