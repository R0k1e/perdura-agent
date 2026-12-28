"""A subscription action that succeeds asks the model nothing.

A real Host runs a Workspace on the CodeRun path with scripted model turns. The
code subscribes a timer, a file watch and a webhook, each with an action. Each
source fires, each action succeeds, and no model request follows.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.config_service import build_test_secret_backend
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.held_schedule_clock import HeldScheduleClock
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.stored_secret import stored_secret
from perdura.abi.plugin.events import EventSubscriptionOrigin
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOrigin, CodeRunOutcome
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed events.subscribe program; it runs no shell command.",
)
def _subscribe_program():
    return code_tool_turn(
        "Watching the three sources.",
        """import json

async def quiet(event):
    return "done"

(me.workspace / "inbox").mkdir(exist_ok=True)
endpoint = await events.webhook.register("orders")
(me.workspace / "endpoint.json").write_text(json.dumps(endpoint))
await events.subscribe(events.source.webhook(endpoint["endpoint_id"]), quiet)
await events.subscribe(
    events.source.file.watch(["inbox/*.txt"], changes=["created"]), quiet
)
await events.subscribe(events.source.timer.after(3), quiet)""",
    )


def _action_outcomes(state: ContextView) -> list[CodeRunOutcome]:
    actions = {
        record.code_run_id
        for record in state.code_runs
        if record.origin is CodeRunOrigin.SUBSCRIPTION
    }
    return [
        item.outcome
        for item in state.code_run_ends
        if item.claim.code_run_id in actions
    ]


@pytest.mark.parametrize("ticks", [4, 5])
async def test_a_timer_keeps_one_firing_while_its_action_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ticks: int
) -> None:
    clock = HeldScheduleClock(monkeypatch)
    turns = (
        code_tool_turn(
            "Hold the first firing.",
            """import asyncio
release = asyncio.Event()
async def tick(event):
    await release.wait()
await events.subscribe(events.source.timer.every(1, max_fires=COUNT), tick)""".replace(
                "COUNT", str(ticks)
            ),
        ),
        "Waiting.",
        code_tool_turn("Release it.", "release.set()"),
        "Released.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Start the timer")
            held = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: bool(
                    state.waiting_timers and state.code_run_ends
                ),
                what="the counted timer to be registered",
            )
            for count in range(1, ticks + 1):
                (due,) = held.waiting_timers
                assert due.due_at is not None
                clock.move_to(due.due_at)
                held = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state, count=count: any(
                        s.fire_count == count for s in state.subscriptions
                    )
                    and bool(state.running_code),
                    what=f"firing {count} while the first is held",
                )
            (timer,) = [
                record for record in held.subscriptions if record.fire_count == ticks
            ]
            assert len(held.running_code) == 1
            assert len(held.pending_firings) == 1
            assert timer.commands.attempts == 0
            assert timer.commands.skipped == ticks - 2
            await post_directed_message(host, context, "Release the first firing")
            ended = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(_action_outcomes(state)) >= 2
                and not state.running_code
                and not state.pending_firings,
                what="the admitted firings to finish",
            )
            assert _action_outcomes(ended) == [CodeRunOutcome.SUCCEEDED] * 2
            prefix = f"/ui-api/v1/contexts/{context}"
            events = (await host.http.get(f"{prefix}/events")).json()
            (event,) = [
                row
                for row in events
                if row["event_id"] == timer.subscription.subscription_id
            ]
            summary = event["command_summary"]
            assert (summary["attempts"], summary["skipped"]) == (2, ticks - 2)
            activity = (
                await host.http.get(f"{prefix}/activity", params={"filter": "events"})
            ).json()
            firings = [
                row
                for row in activity["items"]
                if row["kind"] == "event_fired" and row["event_id"] == event["event_id"]
            ]
            assert len(firings) == ticks
            assert all(row["command_summary"] == summary for row in firings)
            personal = await host.http.post(
                "/ui-api/v1/activity/query", json={"filter": "events"}
            )
            assert personal.status_code == 200, personal.text
            global_firings = [
                row
                for row in personal.json()["items"]
                if row["kind"] == "event_fired" and row["event_id"] == event["event_id"]
            ]
            assert len(global_firings) == ticks
            assert all(row["command_summary"] == summary for row in global_firings)


async def test_a_firing_uses_the_registered_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turns = (
        code_tool_turn(
            "Register two definitions.",
            """(me.workspace / "inbox").mkdir()
async def tick(event):
    (me.workspace / "first").touch()
await events.subscribe(events.source.file.watch(["inbox/*.txt"], changes=["created"]), tick)
async def tick(event):
    (me.workspace / "second").touch()
await events.subscribe(events.source.file.watch(["inbox/*.txt"], changes=["created"]), tick)""",
        ),
        "Registered.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns):
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            await post_directed_message(host, context, "Run both definitions")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: sum(
                    item.subscription.origin is EventSubscriptionOrigin.AGENT
                    for item in state.subscriptions
                )
                == 2
                and bool(state.code_run_ends),
                what="both subscriptions to register",
            )
            workspace = context_workspace_root(tmp_path, ContextId(context))
            (workspace / "inbox" / "trigger.txt").touch()
            ended = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(_action_outcomes(state)) == 2,
                what="both subscriptions to finish",
            )
            assert _action_outcomes(ended) == [CodeRunOutcome.SUCCEEDED] * 2
            assert (workspace / "first").is_file()
            assert (workspace / "second").is_file()


async def test_timer_file_and_webhook_actions_wake_no_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yml").write_text("public_base_url: https://hooks.example.com\n")
    turns = (_subscribe_program(), "Watching.")
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            context = await permitted_workspace_context(host)
            server = host_server_state(host.app)
            await post_directed_message(host, context, "Watch the three sources")
            state = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda current: any(
                    note.text == "Watching." for note in current.notes
                )
                and any(
                    target.context_id == ContextId(context)
                    for record in server.services.runtime.state.webhooks.endpoints
                    for target in record.config.targets
                ),
                what="the three subscriptions",
            )
            requests = inference.request_count
            workspace = context_workspace_root(tmp_path, ContextId(context))
            endpoint = json.loads((workspace / "endpoint.json").read_text())
            binding = next(
                item
                for item in state.record.declarations.secret_bindings
                if item.name == endpoint["secret"]["name"]
            )
            secret = await stored_secret(
                build_test_secret_backend(tmp_path),
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind.CONTEXT,
                    owner_id=context,
                    name=binding.name,
                ),
                binding.revision,
            )
            assert secret is not None
            (workspace / "inbox" / "one.txt").write_text("arrived")
            body = json.dumps({"order": "42"}).encode()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=host.app),
                base_url="http://perdura.test",
            ) as ingress:
                delivered = await ingress.post(
                    f"/ingress/v1/webhooks/{endpoint['endpoint_id']}",
                    content=body,
                    headers={
                        "content-type": "application/json",
                        "x-webhook-signature": hmac.new(
                            secret.encode(), body, hashlib.sha256
                        ).hexdigest(),
                    },
                )
            assert delivered.status_code == 200, delivered.text
            fired = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda current: len(_action_outcomes(current)) >= 3,
                what="the timer, file and webhook actions to settle",
            )
            assert _action_outcomes(fired) == [CodeRunOutcome.SUCCEEDED] * 3
            await anyio.sleep(1)
            assert inference.request_count == requests
