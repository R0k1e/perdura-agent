"""A person's IM message reaches the workspace Perdura reclaimed after its goal."""

from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.scripted_feishu_transport import ScriptedFeishuTransport
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.state import ContextState
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.messaging")]

_AFTER_RECLAIM = "A question after the work was done"


async def _grant_requester(host, owner, transport):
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
        headers={"Idempotency-Key": "grant-exact-requester"},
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
    reason="The synthetic chat identifier is quoted into a fixed conversation activation program; no process or installer is generated.",
)
def _bind_conversation(chat_id: str) -> str:
    return (
        "profiles = await comms.list_configured()\n"
        'profile = next(p for p in profiles if p.platform == "feishu" and p.name == "main")\n'
        f'activation = await profile.activate_for_context(chat_id={chat_id!r}, greeting="Connection ready.")\n'
        'binding_work = await work.create("Bind IM", refs=[me.context], done_when="The confirmation has a terminal provider outcome.")\n'
        "await binding_work.start()\n"
        "await binding_work.wait(activation)\nawait suspend()"
    )


def _answered(state: ContextState) -> bool:
    posted = next(
        (
            item
            for item in state.communication.messages
            if isinstance(item.content, TextMessageContent)
            and item.content.text == _AFTER_RECLAIM
        ),
        None,
    )
    return posted is not None and any(
        run.invocation.communication_origin is not None
        and run.invocation.communication_origin.message_id == posted.message_id
        for run in state.runs
    )


async def test_an_im_message_restores_the_workspace_perdura_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "instance"
    transport = ScriptedFeishuTransport(monkeypatch)
    turns = (
        execute_python_turn(
            "Bind the explicitly configured conversation.",
            _bind_conversation(transport.chat_id),
        ),
        execute_python_turn(
            "Read the acknowledged binding and finish its Work.",
            "await activation.get()\nawait binding_work.complete()\nreturn {}",
        ),
        execute_python_turn("Answer the person.", "return 'answered'"),
    )
    async with scripted_inference(store, monkeypatch, turns) as inference:
        async with open_lane_host(store) as host:
            try:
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
                    headers=headers("configure-feishu", "configure-feishu"),
                )
                assert configured.status_code == 200, configured.text
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await transport.message("discover-chat", "Discover this chat")
                created = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        goal="Bind the requester conversation, then finish",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=(),
                            # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                        ),
                    ),
                    idempotency_key=IdempotencyKey("im-reclaimed-workspace"),
                )
                assert isinstance(created, Success), created
                workspace = str(created.unwrap().context_id)
                await _grant_requester(host, workspace, transport)
                inference.release_first_response()
                state = host_server_state(host.app)
                # The goal returned and nothing else holds the workspace, so
                # Perdura reclaims it; the conversation stays bound to it.
                await wait_for_context_state(
                    state,
                    context_id=workspace,
                    predicate=lambda current: current.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="Perdura reclaims the settled workspace",
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await transport.message("after-reclaim", _AFTER_RECLAIM)
                restored = await wait_for_context_state(
                    state,
                    context_id=workspace,
                    predicate=_answered,
                    what="the IM message admits a Run in the restored workspace",
                )
                assert restored.record.lifecycle is ContextLifecycle.OPEN
            finally:
                inference.release_first_response()
                transport.close()
