"""A workspace whose conversation is one external Feishu chat.

The workspace's code activates the chat and ends. The workspace stays open,
and whichever Host the test starts on the same store opens it again.
"""

from __future__ import annotations

from dataclasses import dataclass

import anyio
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.app.im_session_attachment import im_session_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ChannelId, ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ExecutePythonTurn,
    QueuedInferenceServer,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_FIRST_CHAT_MESSAGE = "Discover this chat"


@dataclass(frozen=True)
class AttachedChat:
    """The workspace, its chat Channel and the two objects its sends need."""

    context_id: str
    channel_id: ChannelId
    account: MessagingAccountPermissionObject
    counterpart: MessagingCounterpartPermissionObject


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The synthetic chat identifier is quoted into a fixed conversation activation program ending with a literal result; no process or installer is generated.",
)
def chat_activation_turns(chat_id: str) -> tuple[ExecutePythonTurn, ...]:
    """The scripted code that attaches the chat; its value ends the inference."""

    return (
        execute_python_turn(
            "Bind the explicitly configured conversation.",
            "profiles = await comms.list_configured()\n"
            'profile = next(p for p in profiles if p.platform == "feishu" and p.name == "main")\n'
            f'activation = profile.activate_for_context(chat_id={chat_id!r}, greeting="Connection ready.")\n'
            "await activation\n" + return_expression(),
        ),
    )


async def set_rules(
    host: LaneHost, context_id: str, rules: dict[object, str], *, key: str
) -> None:
    """Replace the Context's own permission rules with these continuing ones."""

    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    changed = await host.http.patch(
        path,
        headers={"Idempotency-Key": key},
        json={
            "expected_revision": current.json()["revision"],
            "permissions": {
                "rules": [
                    {
                        "object": target.model_dump(mode="json"),
                        "level": level,
                        "lifetime": "continuing",
                    }
                    for target, level in rules.items()
                ]
            },
        },
    )
    assert changed.status_code == 200, changed.text


async def attach_chat(
    host: LaneHost, inference: QueuedInferenceServer, transport: ScriptedFeishuTransport
) -> AttachedChat:
    """Configure the account, attach its chat and let the workspace's code end."""

    inference.hold_first_response()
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
        headers=headers("activate-feishu", "activate-feishu"),
    )
    assert activated.status_code == 200, activated.text
    service = "https://open.feishu.cn"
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
                            "service": service,
                        },
                    }
                ]
            }
        },
        headers=headers("configure-feishu", "configure-feishu"),
    )
    assert configured.status_code == 200, configured.text
    # The workspace is given this message once its code has attached the chat.
    inference.answer_when(_FIRST_CHAT_MESSAGE, "Noted.")
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await transport.message("discover-chat", _FIRST_CHAT_MESSAGE)
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Bind the requester conversation, then finish",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("attached-chat"),
    )
    assert isinstance(created, Success), created
    workspace = str(created.unwrap().context_id)
    account = MessagingAccountPermissionObject(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.instance(),
        platform="feishu",
        profile_name="main",
        account_identity=transport.app_id,
        service_identity=service,
    )
    counterpart = MessagingCounterpartPermissionObject(
        instance_id=account.instance_id,
        account=account,
        counterpart_kind=MessagingCounterpartKind.CHAT,
        counterpart_id=transport.chat_id,
    )
    await set_rules(
        host,
        workspace,
        {account: "read_write", counterpart: "read_write"},
        key="allow-the-chat",
    )
    inference.release_first_response()
    attached = await wait_for_context_state(
        host_server_state(host.app),
        context_id=workspace,
        # A workspace stays open after its goal; the code that bound the chat
        # has ended and so has the inference that ran it.
        predicate=lambda current: (
            bool(current.code_run_ends) and not current.open_code_runs
        ),
        what="the workspace to finish with the chat attached",
    )
    (bound,) = attached.code_run_ends
    assert bound.outcome is CodeRunOutcome.SUCCEEDED, bound.traceback
    return AttachedChat(
        context_id=workspace,
        channel_id=im_session_channel_id(
            ContextId(workspace),
            im_session_endpoint_id("feishu", "main", transport.chat_id),
        ),
        account=account,
        counterpart=counterpart,
    )


__all__ = ["AttachedChat", "attach_chat", "chat_activation_turns", "set_rules"]
