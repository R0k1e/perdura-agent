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
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.kernel.context.code_run_state import CodeRunOrigin, CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]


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


def _action_outcomes(state: ContextState) -> list[CodeRunOutcome]:
    actions = {
        record.code_run_id
        for record in state.code_runs.records
        if record.origin is CodeRunOrigin.SUBSCRIPTION
    }
    return [
        item.outcome
        for item in state.code_runs.settled
        if item.claim.code_run_id in actions
    ]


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
                    note.text == "Watching." for note in current.code_runs.notes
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
            secret = build_test_secret_backend(tmp_path).resolve(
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
