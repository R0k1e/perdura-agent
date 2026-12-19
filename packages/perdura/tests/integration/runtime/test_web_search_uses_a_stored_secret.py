"""A keyed search reads only the named credential of its actual Context."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.host_context_observation import wait_for_context_state, wait_for_run_phase
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    SecretBindingPermissionObject,
    ServicePermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.app.configured_search_service import select_configured_search_service
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.plugins.builtin.web.config_provider import WebSearchPluginConfigProvider
from perdura.primitive.identities import ContextId
from perdura.sdk import ChannelId, Client, IdempotencyKey, MessageRequest
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk._generated.models import PermissionLevel
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.web")

_SEARCH_KEY = "fixture-context-tavily-key"  # pragma: allowlist secret


@pytest.mark.anyio
@pytest.mark.parametrize("key_enabled", [True, False])
async def test_a_context_stored_key_reaches_its_selected_search_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key_enabled: bool
) -> None:
    monkeypatch.setenv("TAVILY_API_KEY", "fixture-ambient-key")
    sent_keys: list[object] = []
    original_send = httpx.AsyncClient.send

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        if request.url.host == "api.tavily.com":
            sent_keys.append(request.headers.get("Authorization"))
            return httpx.Response(
                200,
                request=request,
                json={
                    "results": [
                        {"url": "https://example.test/result", "content": "A result."}
                    ]
                },
            )
        return await original_send(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    root = tmp_path / "instance"
    programs = (
        execute_python_turn(
            "Search with the configured backend.",
            "try:\n"
            "    search = await web.search('scoped credential', num_results=1).handle()\n"
            "    report = {'submitted': True}\n"
            "    await suspend()\n"
            "except Exception as error:\n"
            "    search = None\n"
            "    report = {'error': str(error)}",
        ),
        execute_python_turn(
            "Read the selected backend's result.",
            "if search is not None:\n"
            "    result = await search\n"
            "    report['rows'] = len(result['results'])\n"
            + written_report_return(return_value=None),
        ),
    )
    async with scripted_inference(root, monkeypatch, programs):
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            token = http_app_token(app)
            transport = httpx.ASGITransport(app=app)
            async with (
                httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={"Authorization": f"Bearer {token}"},
                ) as dashboard,
                Client.connect(
                    "http://perdura.test", transport=transport, token=token
                ) as client,
            ):
                personal = await dashboard.get("/ui-api/v1/personal-context")
                assert personal.status_code == 200, personal.text
                context_id = ContextId(personal.json()["context_id"])
                path = f"/ui-api/v1/contexts/{context_id}"
                instance_key = await dashboard.patch(
                    "/ui-api/v1/settings/instance/secrets/TAVILY_API_KEY",
                    json={"decision": "bind", "value": "fixture-instance-key"},
                    headers={"Idempotency-Key": "search-instance-key"},
                )
                assert instance_key.status_code == 200, instance_key.text
                settings = await dashboard.get(f"{path}/settings")
                stored = await dashboard.patch(
                    f"{path}/secrets/TAVILY_API_KEY",
                    json={
                        "expected_revision": settings.json()["revision"],
                        "decision": "bind" if key_enabled else "disable",
                        **({"value": _SEARCH_KEY} if key_enabled else {}),
                    },
                    headers={"Idempotency-Key": "search-context-key"},
                )
                assert stored.status_code == 200, stored.text
                config = await dashboard.get(f"{path}/plugins/tool-web/config")
                assert config.status_code == 200, config.text
                configured = await dashboard.patch(
                    f"{path}/plugins/tool-web/config",
                    json={
                        "expected_revision": config.json()["revision"],
                        "values": {"providers": ["tavily"]},
                        "removals": [],
                    },
                    headers={"Idempotency-Key": "search-context-route"},
                )
                assert configured.status_code == 200, configured.text
                rules = PermissionRulesDraft()
                if key_enabled:
                    runtime = state.services.runtime
                    owner = await runtime.snapshot(context_id)
                    lineage = ContextLineage(nodes=(owner.record,))
                    instance = runtime.state
                    selected = select_configured_search_service(
                        resolve_context(
                            lineage,
                            defaults=instance_execution_settings_with_origin(
                                instance.settings,
                                plugin_configurations=instance.plugins.configurations,
                            ),
                        ),
                        lineage=lineage,
                        instance=instance,
                        inheritance_units=WebSearchPluginConfigProvider().inheritance_units(),
                    )
                    assert selected is not None
                    rules = PermissionRulesDraft(
                        rules=[
                            ObjectPermissionRuleDraft(
                                object=ServicePermissionObject.model_validate(
                                    selected.target.model_dump(mode="json")
                                ),
                                level=PermissionLevel.READ,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                            ObjectPermissionRuleDraft(
                                object=SecretBindingPermissionObject.model_validate(
                                    secret_binding_object(
                                        LOCAL_INSTANCE_ID, selected.credential
                                    ).model_dump(mode="json")
                                ),
                                level=PermissionLevel.READ,
                                lifetime=PermissionRuleLifetime.CONTINUING,
                            ),
                        ]
                    )
                permissions = await dashboard.get(f"{path}/permissions")
                grants = await dashboard.patch(
                    f"{path}/permissions",
                    json={
                        "expected_revision": permissions.json()["revision"],
                        "permissions": rules.model_dump(mode="json"),
                    },
                    headers={"Idempotency-Key": "search-context-permissions"},
                )
                assert grants.status_code == 200, grants.text
                sent = await client.channels.send_message(
                    SdkContextId(context_id),
                    ChannelId(str(operator_channel_id(context_id))),
                    MessageRequest(message="search with the Context credential"),
                    idempotency_key=IdempotencyKey("search-context-message"),
                )
                assert isinstance(sent, Success), sent
                message_id = str(sent.unwrap().message_id)
                admitted = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda snapshot: any(
                        run.invocation.communication_origin is not None
                        and str(run.invocation.communication_origin.message_id)
                        == message_id
                        for run in snapshot.runs
                    ),
                    what="the configured search Run to be admitted",
                )
                (run,) = (
                    run
                    for run in admitted.runs
                    if run.invocation.communication_origin is not None
                    and str(run.invocation.communication_origin.message_id)
                    == message_id
                )
                await wait_for_run_phase(
                    state,
                    context_id=context_id,
                    run_id=run.invocation.run_id,
                    phase=RunPhase.WAITING if key_enabled else RunPhase.SUCCEEDED,
                )
                settled = await wait_for_context_state(
                    state,
                    context_id=context_id,
                    predicate=lambda snapshot: len(snapshot.steps) >= 2
                    and context_execution_status(snapshot)
                    is ContextExecutionStatus.IDLE
                    and any(
                        item.phase is RunPhase.SUCCEEDED
                        and (
                            not key_enabled
                            or item.invocation.run_id != run.invocation.run_id
                        )
                        for item in snapshot.runs
                    ),
                    what="the Context to finish reading its search outcome",
                )
                if key_enabled:
                    assert settled.run(run.invocation.run_id).phase is RunPhase.WAITING
                report = await read_written_json_object(
                    root,
                    context_id,
                    context="Context search key",
                )
                if key_enabled:
                    assert report == {"submitted": True, "rows": 1}
                    assert sent_keys == [f"Bearer {_SEARCH_KEY}"]
                else:
                    assert isinstance(report.get("error"), str)
                    assert "submitted" not in report
                    assert sent_keys == []
                observed = await dashboard.get(f"{path}/plugins/tool-web/config")
                expected_keys = ["tavily_api_key"] if key_enabled else []
                assert (
                    observed.json()["config"]["values"]["configured_keys"]
                    == expected_keys
                )
