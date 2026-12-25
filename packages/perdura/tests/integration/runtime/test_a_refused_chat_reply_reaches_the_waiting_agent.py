"""A chat reply refused for starting with '/' reaches its waiting Agent on a real Host."""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import converse, first_turn_ends
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.inference_phases import SETTLED_PHASES
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.source_failure import EVENT_SOURCE_ITEM_REFUSED
from perdura.kernel.delivery.sends import send_of
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]


async def _grant_chat(host, owner: str, transport: ScriptedFeishuTransport) -> None:
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="feishu",
        profile_name="main",
        account_identity=transport.app_id,
        service_identity="https://open.feishu.cn",
    )
    counterpart = MessagingCounterpartPermissionObject(
        instance_id=account.instance_id,
        account=account,
        counterpart_kind=MessagingCounterpartKind.CHAT,
        counterpart_id=transport.chat_id,
    )
    current = await host.http.get(f"/ui-api/v1/contexts/{owner}/permissions")
    assert current.status_code == 200, current.text
    granted = await host.http.patch(
        f"/ui-api/v1/contexts/{owner}/permissions",
        headers=headers("grant-chat-refusal-test", "grant-chat-refusal-test"),
        json={
            "expected_revision": current.json()["revision"],
            "permissions": {
                "rules": [
                    {
                        "object": target.model_dump(mode="json"),
                        "level": "read_write",
                        "lifetime": "task",
                    }
                    for target in (account, counterpart)
                ]
            },
        },
    )
    assert granted.status_code == 200, granted.text


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Fixed synthetic Feishu activation and message send program; launches no process or installer.",
)
def _ask_in_chat(chat_id: str):
    return execute_python_turn(
        "Attach the chat, open work, and ask the person a question.",
        f"""profiles = await comms.list_configured()
profile = next(p for p in profiles if p.platform == "feishu" and p.name == "main")
outcome = await profile.activate_for_context(chat_id={chat_id!r}, greeting="Ready.")
session = next(
    s for s in await profile.sessions() if s.session_id == outcome["attached_session_id"]
)
item = await work.create("Confirm deployment", done_when="The person answered")
sent = await session.send("Should I deploy?")
await item.update(waiting_for=sent)
sent.message_id""",
    )


def _prompt_text(payload: object) -> str:
    assert isinstance(payload, dict)
    return "\n".join(
        message["content"]
        for message in payload["messages"]
        if isinstance(message["content"], str)
    )


async def test_a_refused_chat_reply_wakes_its_waiting_agent_on_a_real_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    transport = ScriptedFeishuTransport(monkeypatch)
    responses = (
        "Ready.",
        _ask_in_chat(transport.chat_id),
        "Asked in chat.",
        "Noted the discovery.",
    )
    async with (
        scripted_inference(store_root, monkeypatch, responses) as inference,
        open_lane_host(store_root) as host,
    ):
        try:
            catalog = await host.http.get("/ui-api/v1/plugins/catalog")
            assert catalog.status_code == 200, catalog.text
            version = next(
                item["latest_version"]
                for item in catalog.json()["packages"]
                if item["name"] == "feishu"
            )
            activated = await host.http.post(
                f"/ui-api/v1/plugins/feishu/{version}/activate",
                params={"scope": "instance"},
                headers=headers("activate-feishu-l7", "activate-feishu-l7"),
            )
            assert activated.status_code == 200, activated.text
            configured = await host.http.post(
                f"/ui-api/v1/plugins/feishu/{version}/config",
                json={
                    "values": {
                        "profiles": [
                            {
                                "name": "main",
                                "enabled": True,
                                "fields": {
                                    "app_id": transport.app_id,
                                    "app_secret": "synthetic-app-secret",  # pragma: allowlist secret
                                },
                                "account_identity": {
                                    "principal": transport.app_id,
                                    "service": "https://open.feishu.cn",
                                },
                            }
                        ]
                    }
                },
                headers=headers("configure-feishu-l7", "configure-feishu-l7"),
            )
            assert configured.status_code == 200, configured.text
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await transport.message("discover-chat", "Discover this conversation")

            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Coordinate deployment over chat.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("refused-chat-reply-host"),
            )
            assert isinstance(created, Success), created
            owner = str(created.unwrap().context_id)
            await _grant_chat(host, owner, transport)
            await first_turn_ends(host, owner)

            await converse(host, owner, "Ask the person in chat whether to deploy.")
            state = host_server_state(host.app)

            def _delivered_sends(current):
                return [
                    send
                    for operation in current.operations
                    if (send := send_of(operation)) is not None
                    and send.delivered
                    and send.receipt is not None
                    and send.receipt.receipt_id
                ]

            after_send = await wait_for_context_state(
                state,
                context_id=owner,
                predicate=lambda current: (
                    len(current.code_run_ends) >= 1
                    and len(_delivered_sends(current)) >= 2
                    and current.active_inference is None
                    and all(entry.claimed_by is not None for entry in current.inputs)
                ),
                what="the Agent's chat question to be delivered and discovery settled",
            )
            (code_end,) = after_send.code_run_ends
            assert code_end.outcome is CodeRunOutcome.SUCCEEDED, code_end.traceback
            assert code_end.value_excerpt is not None
            sent_message_id = code_end.value_excerpt.strip("'\"")
            question_send = next(
                send
                for send in _delivered_sends(after_send)
                if str(send.message_id) == sent_message_id
            )
            assert question_send.receipt is not None
            provider_question_id = question_send.receipt.receipt_id
            assert provider_question_id

            # An unrelated control command produces no refusal fact.
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await transport.message("unrelated-cmd", "/start")
            payloads_before = len(inference.received_payloads)

            # A reply to the Agent's question starting with "/" is refused by
            # ingress and recorded as event.source_item_refused, waking the Agent.
            inference.enqueue_response(
                "Saw the refusal and will ask again without a slash."
            )
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await transport.message(
                    "refused-reply-1",
                    "/yes, deploy now",
                    parent_id=provider_question_id,
                )
            after_refusal = await wait_for_context_state(
                state,
                context_id=owner,
                predicate=lambda current: (
                    any(
                        entry.name == EVENT_SOURCE_ITEM_REFUSED
                        and entry.claimed_by is not None
                        for entry in current.inputs
                    )
                    and current.active_inference is None
                    and len(
                        [
                            fact
                            for fact in current.inference_facts
                            if fact.phase in SETTLED_PHASES
                        ]
                    )
                    > len(
                        [
                            fact
                            for fact in after_send.inference_facts
                            if fact.phase in SETTLED_PHASES
                        ]
                    )
                ),
                what="the refused-reply fact to wake the waiting Agent",
            )
            payloads_after = list(inference.received_payloads)
        finally:
            transport.close()

    refusal_entries = [
        entry
        for entry in after_refusal.inputs
        if entry.name == EVENT_SOURCE_ITEM_REFUSED
    ]
    assert len(refusal_entries) == 1
    assert len(payloads_after) == payloads_before + 1
    prompt = _prompt_text(payloads_after[-1])
    input_line = prompt.rsplit("[Input]\n", 1)[1].splitlines()[0]
    told = json.loads(input_line)["input"]
    assert told["kind"] == str(EVENT_SOURCE_ITEM_REFUSED)
    assert sent_message_id in told["body"]["item"]
    assert "/" in told["body"]["reason"]
    assert "deploy now" not in json.dumps(told)
