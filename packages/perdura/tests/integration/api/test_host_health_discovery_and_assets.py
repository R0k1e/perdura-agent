"""Real Host health, discovery, assets, Plugin and Ingress contracts.

These cases do not require an execution history projection. The shared worker
lane starts the real Host and retains its packaged-dashboard prerequisite.
"""

from __future__ import annotations

import dataclasses
import gzip
import hashlib
import hmac
import json
import socket
from pathlib import Path

import httpx
import pytest
from helpers.http_sdk_lane_app import (
    LaneHost,
    application_services,
    call_context,
    headers,
    open_shared_lane_host,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.webhook import WebhookEndpointId, WebhookSecretRef
from perdura.api.http.deps import SERVER_STATE_KEY
from perdura.app.application_boundary import MutationCallContext
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
    SubprocessPlaywrightRuntimeProbe,
)
from perdura.kernel.instance.webhooks import (
    REGISTER_WEBHOOK_ENDPOINT,
    RegisterWebhookEndpoint,
    WebhookAuthKind,
    WebhookEndpointConfig,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import CommandId, MessageId, OccurredAt
from returns.result import Success

_WEBHOOK_SECRET = "salvage-webhook-secret-value"  # pragma: allowlist secret


@pytest.mark.asyncio(loop_scope="session")
async def test_model_discovery_uses_the_selected_codex_auth_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    auth_file = tmp_path / "selected-auth.json"
    auth_bytes = json.dumps(
        {
            "tokens": {
                "access_token": "selected-test-token",
                "account_id": "selected-account",
            }
        }
    ).encode()
    auth_file.write_bytes(auth_bytes)
    observed: list[httpx.Request] = []

    def send(
        client: httpx.Client, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        observed.append(request)
        return httpx.Response(
            200,
            request=request,
            json={
                "models": [
                    {
                        "slug": "account-model",
                        "visibility": "list",
                        "supported_in_api": True,
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx.Client, "send", send)
    async with open_shared_lane_host(tmp_path / "instance") as isolated:
        response = await isolated.http.get(
            "/ui-api/v1/runtime/provider-models",
            params={"provider": "openai-codex", "auth_file": str(auth_file)},
            headers=headers("selected-codex-discovery"),
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["source"] == "dynamic", payload
    assert [model["model_name"] for model in payload["models"]] == ["account-model"]
    assert len(observed) == 1
    assert observed[0].headers["Authorization"] == "Bearer selected-test-token"
    assert observed[0].headers["ChatGPT-Account-Id"] == "selected-account"
    assert auth_file.read_bytes() == auth_bytes


@pytest.mark.asyncio(loop_scope="session")
async def test_model_discovery_through_a_refusing_proxy_is_a_transport_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bound socket that never listens: every connection to it is refused.
    refusing = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    refusing.bind(("127.0.0.1", 0))
    proxy_port = refusing.getsockname()[1]
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port}")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "discovery-test-token")
    try:
        async with open_shared_lane_host(tmp_path / "instance") as isolated:
            response = await isolated.http.get(
                "/ui-api/v1/runtime/provider-models",
                params={"provider": "claude-code"},
                headers=headers("discovery-through-refusing-proxy"),
            )
    finally:
        refusing.close()
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["source"] == "unavailable", payload
    assert payload["error_code"] == "transport_failed", payload
    assert payload["models"] == []


@pytest.mark.asyncio(loop_scope="session")
async def test_subscription_probe_accepts_absent_api_key_reference(
    host: LaneHost, tmp_path: Path
) -> None:
    response = await host.http.post(
        "/ui-api/v1/setup/provider/test",
        json={
            "model_entry": {
                "model_id": "subscription-probe",
                "model_name": "subscription-model",
                "protocol": "openai-codex",
                "api_key_ref": "",
                "args": {"auth_file": str(tmp_path / "missing-auth.json")},
            }
        },
        headers=headers("subscription-health", "subscription-health-key"),
    )
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is False
    assert response.json()["error_code"] == "authentication_failed"


@pytest.mark.asyncio(loop_scope="session")
async def test_running_host_reports_its_live_plugin_runtime(
    host: LaneHost, tmp_path: Path
) -> None:
    del host
    root = tmp_path / "plugin-health"
    root.mkdir()
    async with open_shared_lane_host(root) as isolated:
        response = await isolated.http.post(
            "/ui-api/v1/health/check",
            json={"profile": "plugins"},
            headers=headers("live-plugin-health", "live-plugin-health-key"),
        )
        assert response.status_code == 200, response.text
        plugins = [
            item
            for item in response.json()["items"]
            if item["id"].startswith("plugins.")
        ]
        assert plugins
        assert {item["status"] for item in plugins} == {"ok"}


@pytest.mark.asyncio(loop_scope="session")
async def test_optional_browser_absence_is_visible_without_failed_health(
    host: LaneHost, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        SubprocessPlaywrightRuntimeProbe,
        "probe",
        lambda self: PlaywrightProbeResult(
            status=PlaywrightProbeStatus.FAILED,
            package_version="test",
            executable_path="",
            reason="Chromium absent",
        ),
    )
    del host
    root = tmp_path / "optional-browser-health"
    root.mkdir()
    async with open_shared_lane_host(root) as isolated:
        response = await isolated.http.post(
            "/ui-api/v1/health/check",
            json={"profile": "runtime"},
            headers=headers("optional-browser-health", "optional-browser-health-key"),
        )
        assert response.status_code == 200, response.text
        items = {item["id"]: item for item in response.json()["items"]}
        assert items["runtime.playwright"]["status"] == "ok"
        assert items["runtime.playwright"]["code"] == "optional-unavailable"


async def _provision_webhook_credential(
    host: LaneHost, name: str
) -> SecretBindingMetadata:
    """Commit one webhook signing credential as an instance secret binding."""
    services = application_services(host)
    written = await host.loop.run(
        lambda: services.settings.dashboard_write_instance_secret(
            MutationCallContext(
                call=call_context(f"provision-{name}"),
                idempotency_key=IdempotencyKey(f"provision-{name}"),
            ),
            services.runtime,
            name,
            _WEBHOOK_SECRET,
        )
    )
    if not isinstance(written, Success):
        raise RuntimeError(
            "_provision_webhook_credential: instance secret provisioning failed; "
            f"name={name!r} error={written.failure()!r}"
        )
    binding = next(
        item
        for item in services.runtime.state.settings.secret_bindings
        if item.name == name
    )
    return SecretBindingMetadata(
        name=binding.name,
        owner=IMProfileOwner.instance(),
        binding_identity=binding.binding_identity,
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_plugin_activation_and_removal_address_exact_package_identities(
    host: LaneHost,
) -> None:
    implicit_latest = await host.http.post(
        "/ui-api/v1/plugins/email/activate",
        params={"scope": "instance"},
        headers=headers("plugins-activate-implicit", "plugins-activate-implicit-key"),
    )
    builtin_removal = await host.http.delete(
        "/ui-api/v1/plugins/email/0.1.0",
        headers=headers("plugins-remove-builtin", "plugins-remove-builtin-key"),
    )
    unknown_version_removal = await host.http.delete(
        "/ui-api/v1/plugins/email/9.9.9",
        headers=headers("plugins-remove-version", "plugins-remove-version-key"),
    )

    assert implicit_latest.status_code == 405
    assert builtin_removal.status_code == 200
    assert builtin_removal.json()["refusal"]["kind"] == "builtin"
    assert unknown_version_removal.status_code == 200
    assert unknown_version_removal.json()["refusal"]["kind"] == "absent"


@pytest.mark.asyncio(loop_scope="session")
async def test_runtime_surfaces_are_declared_by_the_plugin_not_a_legacy_kind_gate(
    host: LaneHost,
) -> None:
    ports = await host.http.get(
        "/ui-api/v1/plugins/tool-web/ports", headers=headers("plugins-ports")
    )
    contract = await host.http.get(
        "/ui-api/v1/plugins/feishu/im/contract",
        headers=headers("plugins-contract"),
    )
    connections = await host.http.get(
        "/ui-api/v1/plugins/im/connections",
        headers=headers("plugins-connections"),
    )

    assert ports.status_code == 200
    assert ports.json()["plugin_name"] == "tool-web"
    assert isinstance(ports.json()["ports"], list)
    assert contract.status_code == 200
    assert contract.json()["platform"] == "feishu"
    retired_plugin_kind_gate_field = "kind"
    assert retired_plugin_kind_gate_field not in contract.json()
    assert connections.status_code == 200
    assert connections.json() == []


@pytest.mark.asyncio(loop_scope="session")
async def test_unknown_plugins_return_contextual_not_found(host: LaneHost) -> None:
    removed_name_only_config = await host.http.get(
        "/ui-api/v1/plugins/absent-plugin/config",
        headers=headers("plugins-unknown-config"),
    )
    unknown_config = await host.http.get(
        "/ui-api/v1/plugins/absent-plugin/1.0.0/config",
        headers=headers("plugins-unknown-versioned-config"),
    )
    unknown_contract = await host.http.get(
        "/ui-api/v1/plugins/absent-plugin/im/contract",
        headers=headers("plugins-unknown-contract"),
    )

    assert removed_name_only_config.status_code == 405
    assert unknown_config.status_code == 404
    assert unknown_config.json()["detail"]["code"] == "not_found"
    assert "absent-plugin" in unknown_config.json()["detail"]["message"]
    assert unknown_contract.status_code == 404
    assert unknown_contract.json()["detail"]["code"] == "not_found"


@pytest.mark.asyncio(loop_scope="session")
async def test_invalid_webhook_signatures_are_rejected_before_delivery(
    host: LaneHost,
) -> None:
    binding = await _provision_webhook_credential(host, "SALVAGE_WEBHOOK_SECRET")
    services = application_services(host)
    registration = Command(
        command_id=CommandId("recovered:register-salvage-webhook"),
        name=REGISTER_WEBHOOK_ENDPOINT,
        data=RegisterWebhookEndpoint(
            config=WebhookEndpointConfig(
                endpoint_id=WebhookEndpointId("salvage-endpoint"),
                provider="salvage",
                auth_kind=WebhookAuthKind.HMAC_SHA256,
                credential_ref=WebhookSecretRef("SALVAGE_WEBHOOK_SECRET"),
                credential_binding=binding,
                deliver_only=True,
            ),
            message_id=MessageId("recovered:register-salvage-webhook:0"),
            occurred_at=OccurredAt(1.0),
        ),
    )
    await host.loop.run(lambda: services.runtime.submit_instance(registration))
    body = json.dumps({"event": "ping"}).encode("utf-8")
    signature = hmac.new(
        _WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()

    rejected = await host.http.post(
        "/ingress/v1/webhooks/salvage-endpoint",
        content=body,
        headers={
            **headers("webhook-invalid"),
            "content-type": "application/json",
            "x-webhook-signature": "0" * 64,
        },
    )
    accepted = await host.http.post(
        "/ingress/v1/webhooks/salvage-endpoint",
        content=body,
        headers={
            **headers("webhook-valid"),
            "content-type": "application/json",
            "x-webhook-signature": signature,
        },
    )

    assert rejected.status_code == 401
    assert accepted.status_code == 200


@pytest.mark.asyncio(loop_scope="session")
async def test_webhook_results_never_expose_signing_secrets(host: LaneHost) -> None:
    binding = await _provision_webhook_credential(host, "REDACTED_WEBHOOK_SECRET")
    services = application_services(host)
    registration = Command(
        command_id=CommandId("recovered:register-redacted-webhook"),
        name=REGISTER_WEBHOOK_ENDPOINT,
        data=RegisterWebhookEndpoint(
            config=WebhookEndpointConfig(
                endpoint_id=WebhookEndpointId("redacted-endpoint"),
                provider="salvage",
                auth_kind=WebhookAuthKind.HMAC_SHA256,
                credential_ref=WebhookSecretRef("REDACTED_WEBHOOK_SECRET"),
                credential_binding=binding,
                deliver_only=True,
            ),
            message_id=MessageId("recovered:register-redacted-webhook:0"),
            occurred_at=OccurredAt(2.0),
        ),
    )
    await host.loop.run(lambda: services.runtime.submit_instance(registration))
    body = json.dumps({"event": "redaction"}).encode("utf-8")
    signature = hmac.new(
        _WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()

    accepted = await host.http.post(
        "/ingress/v1/webhooks/redacted-endpoint",
        content=body,
        headers={
            **headers("webhook-redaction"),
            "content-type": "application/json",
            "x-webhook-signature": signature,
        },
    )
    rejected = await host.http.post(
        "/ingress/v1/webhooks/redacted-endpoint",
        content=body,
        headers={
            **headers("webhook-redaction-invalid"),
            "content-type": "application/json",
            "x-webhook-signature": "1" * 64,
        },
    )

    assert accepted.status_code == 200
    assert _WEBHOOK_SECRET not in accepted.text
    protected_credential_name = "REDACTED_WEBHOOK_SECRET"
    assert protected_credential_name not in accepted.text
    assert _WEBHOOK_SECRET not in rejected.text
    private_credential_reference_field = "credential_ref"
    assert private_credential_reference_field not in rejected.text


@pytest.mark.asyncio(loop_scope="session")
async def test_latest_health_prefers_persisted_reports_over_the_quick_fallback(
    host: LaneHost,
) -> None:
    fallback = await host.http.get(
        "/ui-api/v1/health", headers=headers("health-fallback")
    )
    persisted = await host.http.post(
        "/ui-api/v1/health/check",
        json={"profile": "startup"},
        headers=headers("health-persist", "health-persist-key"),
    )
    latest = await host.http.get("/ui-api/v1/health", headers=headers("health-latest"))

    assert fallback.status_code == 200
    assert fallback.json()["profile"] == "quick"
    assert persisted.status_code == 200
    assert persisted.json()["profile"] == "startup"
    persisted_items = {item["id"]: item for item in persisted.json()["items"]}
    assert persisted_items["runtime.phase"]["status"] == "ok"
    assert latest.status_code == 200
    assert latest.json()["profile"] == "startup"


@pytest.mark.asyncio(loop_scope="session")
async def test_missing_model_and_credential_become_itemized_public_results(
    host: LaneHost,
) -> None:
    report = await host.http.post(
        "/ui-api/v1/health/check",
        json={"profile": "quick"},
        headers=headers("health-items", "health-items-key"),
    )
    items = {item["id"]: item for item in report.json()["items"]}

    assert report.status_code == 200
    assert report.json()["status"] in {"ok", "warn", "failed"}
    assert "model.config" in items
    assert items["model.config"]["status"] in {"ok", "warn", "failed"}
    assert items["model.config"]["guide"] is not None


@pytest.mark.asyncio(loop_scope="session")
async def test_fetch_failures_stay_visible_instead_of_an_opaque_server_error(
    host: LaneHost,
) -> None:
    provider_models = await host.http.get(
        "/ui-api/v1/runtime/provider-models",
        params={"provider": "anthropic"},
        headers=headers("health-provider-models"),
    )

    assert provider_models.status_code == 200
    assert provider_models.json()["provider"] == "anthropic"
    assert provider_models.json()["source"] in {"unavailable", "remote", "cache"}


@pytest.mark.asyncio(loop_scope="session")
async def test_root_application_and_binary_assets_are_served_with_media_types(
    host: LaneHost,
    tmp_path: Path,
) -> None:
    assets_root = tmp_path / "dashboard-assets"
    assets_root.mkdir(parents=True, exist_ok=True)
    (assets_root / "assets").mkdir()
    (assets_root / "index.html").write_text(
        '<!doctype html><script src="/dashboard/app/assets/app-Abc12345.js"></script>',
        encoding="utf-8",
    )
    (assets_root / "theme.css").write_text(":root {}", encoding="utf-8")
    script_body = b"export {};"
    (assets_root / "assets" / "app-Abc12345.js").write_bytes(script_body)
    (assets_root / "assets" / "app-Abc12345.js.gz").write_bytes(
        gzip.compress(script_body)
    )
    # RFC 7932 stream for the same script, generated by the Dashboard build compressor.
    (assets_root / "assets" / "app-Abc12345.js.br").write_bytes(
        bytes.fromhex("8b04806578706f7274207b7d3b03")  # pragma: allowlist secret
    )
    (assets_root / "assets" / "brand.woff2").write_bytes(b"\x77\x4f\x46\x32\x00\x01")

    (assets_root / "contract-identity").write_text(
        host.app.state.dashboard_contract_identity, encoding="utf-8"
    )
    state = getattr(host.app.state, SERVER_STATE_KEY)
    setattr(
        host.app.state,
        SERVER_STATE_KEY,
        dataclasses.replace(state, dashboard_assets_dir=assets_root),
    )
    try:
        root = await host.http.get("/dashboard/ui", headers=headers("discovery-root"))
        script = await host.http.get(
            "/dashboard/app/assets/app-Abc12345.js",
            headers={**headers("discovery-script"), "Accept-Encoding": "identity"},
        )
        font = await host.http.get(
            "/dashboard/app/assets/brand.woff2",
            headers={**headers("discovery-font"), "Accept-Encoding": "identity"},
        )
        for accepted, expected in (
            ("gzip", "gzip"),
            ("br, gzip", "br"),
            ("br;q=0, gzip;q=0.5", "gzip"),
            ("gzip;q=0, br;q=0", None),
            ("identity;q=1, gzip;q=0.5", None),
        ):
            async with host.http.stream(
                "GET",
                "/dashboard/app/assets/app-Abc12345.js",
                headers={**headers("encoded-script"), "Accept-Encoding": accepted},
            ) as encoded:
                wire = b"".join([part async for part in encoded.aiter_raw()])
                assert encoded.status_code == 200
                assert encoded.headers.get("content-encoding") == expected
                assert encoded.headers["vary"] == "Accept-Encoding"
                suffix = {"br": ".br", "gzip": ".gz", None: ""}[expected]
                assert (
                    wire
                    == (
                        assets_root / "assets" / f"app-Abc12345.js{suffix}"
                    ).read_bytes()
                )
                assert int(encoded.headers["content-length"]) == len(wire)
    finally:
        setattr(host.app.state, SERVER_STATE_KEY, state)

    assert root.status_code == 200
    assert root.headers["content-type"].startswith("text/html")
    assert script.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert root.headers["cache-control"] == "no-store, must-revalidate"
    assert script.status_code == 200
    assert script.headers["content-type"].startswith(
        ("text/javascript", "application/javascript")
    )
    assert font.status_code == 200
    assert font.content == b"\x77\x4f\x46\x32\x00\x01"
    assert font.headers["content-type"].startswith("font/")


@pytest.mark.asyncio(loop_scope="session")
async def test_first_run_exposes_setup_and_health_without_a_legacy_alias(
    host: LaneHost,
    tmp_path: Path,
) -> None:
    fresh_root = tmp_path / "first-run" / "instance"
    fresh_root.mkdir(parents=True, exist_ok=True)

    async with open_shared_lane_host(fresh_root) as fresh:
        setup = await fresh.http.get(
            "/ui-api/v1/setup/status", headers=headers("first-run-setup")
        )
        health = await fresh.http.get(
            "/ui-api/v1/health", headers=headers("first-run-health")
        )
        legacy_dashboard = await fresh.http.get(
            "/dashboard/jobs", headers=headers("first-run-legacy-dashboard")
        )
        legacy_setup = await fresh.http.get(
            "/setup/status", headers=headers("first-run-legacy-setup")
        )

    assert setup.status_code == 200
    assert setup.json() == {"phase": "not_started"}
    assert health.status_code == 200
    assert health.json()["items"]
    assert legacy_dashboard.status_code == 404
    assert legacy_setup.status_code == 404


@pytest.mark.asyncio(loop_scope="session")
async def test_unknown_webhook_endpoints_return_typed_not_found(
    host: LaneHost,
) -> None:
    ingest = await host.http.post(
        "/ingress/v1/webhooks/absent-endpoint",
        json={"event": "ping"},
        headers=headers("webhook-unknown-ingest"),
    )
    validate = await host.http.get(
        "/ingress/v1/webhooks/absent-endpoint",
        params={"validationToken": "probe"},
        headers=headers("webhook-unknown-validate"),
    )

    assert ingest.status_code == 404
    assert ingest.json()["detail"]["code"] == "not_found"
    assert "absent-endpoint" in ingest.json()["detail"]["message"]
    assert validate.status_code == 404
    assert validate.json()["detail"]["code"] == "not_found"


@pytest.mark.asyncio(loop_scope="session")
async def test_plane_schemas_and_sdk_keep_diagnostics_out_of_public_capabilities(
    host: LaneHost,
) -> None:
    forbidden_route_terms = ("trajectory", "stress")
    paths: list[str] = []
    for endpoint in (
        "/api/v1/openapi.json",
        "/ui-api/v1/openapi.json",
        "/ingress/v1/openapi.json",
        "/bridge/v1/openapi.json",
        "/host/openapi.json",
    ):
        response = await host.http.get(endpoint, headers=headers(f"schema{endpoint}"))
        assert response.status_code == 200, response.text
        paths.extend(response.json()["paths"])
    assert paths
    assert all(term not in path for path in paths for term in forbidden_route_terms)
    assert not hasattr(host.sdk, "trajectory")
    assert not hasattr(host.sdk, "observability")


@pytest.mark.asyncio(loop_scope="session")
async def test_instance_catalog_preserves_builtin_email_artifact_metadata(
    host: LaneHost,
) -> None:
    response = await host.http.get(
        "/ui-api/v1/plugins/catalog", headers=headers("plugins-catalog")
    )
    assert response.status_code == 200, response.text
    packages = response.json()["packages"]
    email = next(package for package in packages if package["name"] == "email")
    version = email["versions"][0]
    assert version["version"] == email["latest_version"]
    assert version["artifact_location"] == "builtin"
    assert version["content_digest"]
    assert set(version["surfaces"]) >= {"im"}
    assert version["removable"] is False
    private_registry_name = "registry"
    assert private_registry_name not in response.text.lower()


pytestmark = pytest.mark.contract_family("public.api")
