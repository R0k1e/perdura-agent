"""A package written for v0.1.4 still changes the interval of a timer.

The same bytes ran on v0.1.4: the timer took the new interval, kept its
identity and waited for the new time only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import converse
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import EventSubscriptionStatus, TimerEverySource
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.sdk import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_PACKAGE = Path(__file__).parents[2] / "fixtures/v0_1_4_plugins/timer_replacer"
_REPLACE = """
timer = await events.subscribe(source=events.source.timer.every(3600, max_fires=5))
await replacer.every(timer.subscription_id, 7200)
"""


async def test_a_package_gives_a_timer_another_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    package = build_canonical_plugin_package(_PACKAGE)
    async with (
        scripted_inference(
            root, monkeypatch, (execute_python_turn("Slow it down.", _REPLACE), "Done.")
        ),
        open_lane_host(root) as host,
    ):
        uploaded = await host.http.post(
            "/ui-api/v1/plugins/package",
            files={"file": ("package.zip", package.content, "application/zip")},
            headers=headers("upload", "upload"),
        )
        assert uploaded.status_code == 200, uploaded.text
        made = await host.http.post(
            "/ui-api/v1/contexts",
            json={"name": "Timers"},
            headers=headers("make", "make"),
        )
        context_id = made.json()["context_id"]
        plugins = await host.http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
        bound = await host.http.patch(
            f"/ui-api/v1/contexts/{context_id}/plugins/replacer/binding",
            json={
                "expected_revision": plugins.json()["revision"],
                "decision": "bind",
                "version": "1.0.0",
            },
            headers=headers("bind", "bind"),
        )
        assert bound.status_code == 200, bound.text
        await converse(host, context_id, "Slow the timer down.")

        def settled(state: ContextView) -> bool:
            return bool(state.inference_facts) and all(
                fact.phase is RunPhase.SUCCEEDED for fact in state.inference_facts
            )

        state = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=settled,
            what="the code that replaced the timer to settle",
        )
        (timer,) = (
            record
            for record in state.subscriptions
            if isinstance(record.subscription.source, TimerEverySource)
        )
        assert timer.subscription.source.seconds == 7200
        assert timer.status is EventSubscriptionStatus.ACTIVE
        listed = await host.sdk.events.list_events(ContextId(context_id))
        (shown,) = (
            event
            for event in listed.unwrap().root
            if event.event_id == timer.subscription.subscription_id
        )
        assert shown.fire_count == 0
        assert shown.next_fire_at is not None
        assert shown.next_fire_at - shown.registered_at >= 7200
