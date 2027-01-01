"""Manual token liveness preserves operator provenance, not authentication."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from helpers.builtin_plugins import builtin_plugin_module
from helpers.context_view import view_context
from helpers.host_context_observation import (
    PARK_PROGRAM,
    parked,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmissionOrigin
from perdura.abi.plugin.im_setup_permission import im_setup_permission
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.app import context_settings_use_cases
from perdura.contracts.dashboard.context_permissions import (
    DashboardContextPermissionsView,
)
from perdura.contracts.dashboard.contexts import DashboardPersonalContextView
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.plugins.builtin.weixin.adapter import DEFAULT_WEIXIN_CDN_BASE_URL
from perdura.plugins.builtin.weixin.permission_identity import (
    weixin_permission_identity,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_FIELDS = {
    "account_id": "operator-configured-bot",
    "token": "isolated-manual-weixin-token",  # pragma: allowlist secret
    "base_url": "https://weixin.example.test/api/",
}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The two fixed Agent programs call native Weixin setup and consume its held JSON report; written_report_return adds only the fixed report file writer and the held report return, with no caller-supplied code, subprocess, or installer command.",
)
@pytest.mark.parametrize("source", ("operator", "agent", "agent_none"))
async def test_manual_liveness_does_not_authenticate_an_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    requests: list[httpx.Request] = []
    idle = asyncio.Event()

    async def token_liveness(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.path == "/api/ilink/bot/getupdates"
        if len(requests) > 1:
            await idle.wait()
        return httpx.Response(200, json={"ret": 0, "msgs": []})

    def local_provider_client(_egress, _base):
        return httpx.AsyncClient(transport=httpx.MockTransport(token_liveness))

    # Keep the production checker and its CREDENTIAL_VALID-only proof. Only
    # the external HTTP transport is synthetic; it cannot report an identity.
    adapter = builtin_plugin_module("weixin", "adapter")
    monkeypatch.setattr(adapter, "host_configured_client", local_provider_client)
    code = """report = {"refused": False}
try:
    handle = comms.weixin.setup.begin(
        name="main", scope="context", account_id="operator-configured-bot",
        token="isolated-manual-weixin-token", base_url="https://weixin.example.test/api/"
    )
    report["status"] = await handle
except Exception as error:
    report["refused"] = True
    report["error_type"] = type(error).__name__
"""
    root = tmp_path / "manual-provenance-instance"
    responses = (
        ()
        if source == "operator"
        else (
            *(
                (
                    execute_python_turn(
                        "Wait for the operator to configure setup.",
                        "await events.subscribe(source=events.source.timer.after(3600.0))\n"
                        + PARK_PROGRAM,
                    ),
                )
                if source == "agent_none"
                else ()
            ),
            execute_python_turn("Try manual setup", code),
            execute_python_turn(
                "Report the observed setup outcome",
                written_report_return(),
            ),
        )
    )
    async with scripted_inference(root, monkeypatch, responses):
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as dashboard:
                if source == "operator":
                    response = await dashboard.get("/ui-api/v1/personal-context")
                    assert response.status_code == 200, response.text
                    owner = DashboardPersonalContextView.model_validate(response.json())
                    context_id = ContextId(owner.context_id)
                    response = await dashboard.post(
                        "/ui-api/v1/plugins/weixin/im/sessions",
                        headers={"Idempotency-Key": "operator-manual-setup"},
                        json={
                            "platform": "weixin",
                            "name": "main",
                            "owner": IMProfileOwner.context(context_id).model_dump(
                                mode="json"
                            ),
                            "fields": _FIELDS,
                        },
                    )
                    assert response.status_code == 200, response.text
                    assert response.json()["state"] == "completed", response.text
                else:
                    async with Client.connect(
                        "http://perdura.test",
                        transport=transport,
                        token=http_app_token(app),
                    ) as client:
                        created = await client.contexts.create(
                            ContextCreateRequest(
                                instructions="Try manual account setup without operator admission.",
                                spec=ContextCreateSpec(
                                    model_id="fake-model", mcp_servers=()
                                ),
                            ),
                            idempotency_key=IdempotencyKey(f"manual-{source}"),
                        )
                        assert isinstance(created, Success), created
                        workspace = created.unwrap()
                        context_id = ContextId(workspace.context_id)
                    if source == "agent_none":
                        # Each inference freezes its permission basis at admission.
                        # Install the rule between inferences so this scenario exercises
                        # a pre-existing NONE rule on the setup call.
                        await wait_for_context_state(
                            state,
                            context_id=str(context_id),
                            predicate=parked,
                            what="the initial inference to park",
                        )
                        path = f"/ui-api/v1/contexts/{context_id}/permissions"
                        response = await dashboard.get(path)
                        assert response.status_code == 200, response.text
                        current = DashboardContextPermissionsView.model_validate(
                            response.json()
                        )
                        requirement = im_setup_permission(
                            LOCAL_INSTANCE_ID,
                            context_id,
                            platform="weixin",
                            name="main",
                        )
                        with monkeypatch.context() as earlier:
                            # An earlier version stored such a rule without this check.
                            earlier.setattr(
                                context_settings_use_cases,
                                "rule_without_effect",
                                lambda _: None,
                            )
                            response = await dashboard.patch(
                                path,
                                headers={"Idempotency-Key": "refuse-manual-setup"},
                                json={
                                    "expected_revision": current.revision,
                                    "permissions": PermissionRulesDraft(
                                        rules=(
                                            ObjectPermissionRuleDraft(
                                                object=requirement.object,
                                                level=PermissionLevel.NONE,
                                                lifetime=PermissionRuleLifetime.CONTINUING,
                                            ),
                                        )
                                    ).model_dump(mode="json"),
                                },
                            )
                        assert response.status_code == 200, response.text
                        response = await dashboard.post(
                            f"/api/v1/contexts/{context_id}/channels/{workspace.channel_id}/messages",
                            headers={"Idempotency-Key": "try-manual-setup"},
                            json={"message": "Try manual account setup now."},
                        )
                        assert response.status_code == 200, response.text
                    await wait_for_context_state(
                        state,
                        context_id=str(context_id),
                        predicate=lambda observed: (
                            len(facts := observed.inference_facts)
                            == (2 if source == "agent_none" else 1)
                            and facts[-1].phase is RunPhase.SUCCEEDED
                            and parked(observed)
                        ),
                        what="manual setup refusal and report completion",
                    )
                    completed = await view_context(state.services.runtime, context_id)
                    assert completed is not None
                    assert completed.latest_phase is RunPhase.SUCCEEDED
                    report = await read_written_json_object(
                        root, context_id, context="manual provenance"
                    )
                    # A stored NONE rule is not a denial. Manual setup still
                    # completes, the same way it does without that rule.
                    assert report["refused"] is False, report
                    assert report["status"]["status"] == "completed", report
                snapshot = await view_context(state.services.runtime, context_id)
                assert snapshot is not None
                configs = tuple(
                    item
                    for item in snapshot.record.declarations.plugin_configurations
                    if item.name == "weixin"
                )
                if source == "operator":
                    assert len(configs) == 1
                    (admission,) = configs[0].credential_admissions
                    expected = weixin_permission_identity(
                        _FIELDS["account_id"],
                        _FIELDS["base_url"],
                        DEFAULT_WEIXIN_CDN_BASE_URL,
                    )
                    assert (
                        admission.origin
                        is MessagingCredentialAdmissionOrigin.OPERATOR_WRITER
                    )
                    assert admission.verified_revisions is None
                    assert admission.account.account_identity == expected.principal
                    assert admission.account.service_identity == expected.service
                    binding = next(
                        item
                        for item in snapshot.record.declarations.secret_bindings
                        if item.binding_identity
                        == admission.credentials[0].binding.binding_identity
                    )
                    assert binding.name == admission.credentials[0].binding.name
                else:
                    assert all(not item.credential_admissions for item in configs)
                    for item in configs:
                        profiles = item.config.values.get("profiles", [])
                        assert isinstance(profiles, list)
                        assert len(profiles) == 1
                        assert isinstance(profiles[0], dict)
                        assert profiles[0].get("account_identity") is None
                assert requests
