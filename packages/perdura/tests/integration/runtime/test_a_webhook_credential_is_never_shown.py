"""The verifying webhook credential is used and never shown as plaintext."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from helpers.config_service import build_test_secret_backend
from helpers.context_view import view_context
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.stored_secret import stored_secret
from helpers.tool_sandbox_lane_support import (
    execute_agent_program,
    patch_context_permission_rules,
    read_written_json_object,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    WebhookEndpointPermissionObject,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import Client, ContextCreated
from perdura.sdk._generated.models import (
    OwnerScopeKind,
    PermissionLevel,
)

_PUBLIC_BASE = "https://hooks.example.com"
_INSTANCE_OVERLAY = f"public_base_url: {_PUBLIC_BASE}\n"


def _hmac_header(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@asynccontextmanager
async def _open_host(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    turns: tuple[object, ...],
) -> AsyncIterator[tuple[FastAPI, Client, QueuedInferenceServer]]:
    store_root.mkdir(parents=True, exist_ok=True)
    (store_root / "config.yml").write_text(_INSTANCE_OVERLAY, encoding="utf-8")
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                yield app, client, inference


def _configure_webhook_endpoint(
    app: FastAPI,
    endpoint_id: str,
) -> Callable[[ContextCreated], Awaitable[None]]:
    async def configure(created: ContextCreated) -> None:
        permissions = PermissionRulesDraft(
            rules=[
                ObjectPermissionRuleDraft(
                    object=WebhookEndpointPermissionObject(
                        instance_id=str(LOCAL_INSTANCE_ID),
                        owner=IMProfileOwner(
                            scope=OwnerScopeKind.CONTEXT,
                            owner_id=str(created.context_id),
                        ),
                        endpoint_identity=endpoint_id,
                    ),
                    level=PermissionLevel.READ_WRITE,
                    lifetime=PermissionRuleLifetime.TASK,
                ),
            ]
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as http:
            await patch_context_permission_rules(
                http,
                str(created.context_id),
                permissions,
                idempotency_key=f"webhook-credential-rules:{created.context_id}",
            )

    return configure


def _walk(value: object) -> str:
    return json.dumps(value, default=str)


@pytest.mark.anyio
async def test_the_generated_credential_is_absent_from_agent_visible_surfaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    program = execute_python_turn(
        "Registering a webhook endpoint.",
        """endpoint = await events.webhook.register("orders", endpoint_id="orders-credential")
listed = await events.webhook.list()
report = {"endpoint": endpoint, "listed": listed}
"""
        + written_report_return(),
    )
    async with _open_host(store_root, monkeypatch, (program,)) as (
        app,
        client,
        inference,
    ):
        run = await execute_agent_program(
            client,
            "register for credential hiding",
            inference=inference,
            configure_created=_configure_webhook_endpoint(app, "orders-credential"),
        )
        context_id = ContextId(run.context_id)
        report = await read_written_json_object(
            store_root, context_id, context="credential hiding"
        )
        secret_name = report["endpoint"]["secret"]["name"]
        runtime = host_server_state(app).services.runtime
        context_state = await view_context(runtime, context_id)
        binding = next(
            item
            for item in context_state.record.declarations.secret_bindings
            if item.name == secret_name
        )
        secret = await stored_secret(
            build_test_secret_backend(store_root),
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=str(context_id),
                name=secret_name,
            ),
            binding.revision,
        )
        assert secret is not None
        body = json.dumps({"echo": secret, "ok": True}).encode("utf-8")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://perdura.test"
        ) as http:
            response = await http.post(
                f"/ingress/v1/webhooks/{report['endpoint']['endpoint_id']}",
                content=body,
                headers={
                    "content-type": "application/json",
                    "x-webhook-signature": _hmac_header(body, secret),
                },
            )
        assert response.status_code == 200, response.text
        steps = await read_test_context_steps(store_root, context_id)
        context = await read_test_context_step_context(
            store_root, context_id, steps[0].step_id
        )
        visible = _walk(
            {
                "report": report,
                "ingress": response.text,
                "context": context.model_dump(mode="json"),
            }
        )
        assert secret not in visible
        deliveries = [
            record
            for record in runtime.state.webhooks.deliveries
            if str(record.delivery.endpoint_id) == report["endpoint"]["endpoint_id"]
        ]
        assert deliveries
        recorded = _walk([record.delivery.payload for record in deliveries])
        assert secret not in recorded


@pytest.mark.anyio
async def test_ingress_limits_failed_auth_and_preserves_delivery_receipt_idempotency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    program = execute_python_turn(
        "Register a webhook endpoint for ingress authentication.",
        'endpoint = await events.webhook.register("ingress-auth", endpoint_id="ingress-auth-credential")\nreport = {"endpoint": endpoint}\n'
        + written_report_return(),
    )
    async with _open_host(store_root, monkeypatch, (program,)) as (
        app,
        client,
        inference,
    ):
        run = await execute_agent_program(
            client,
            "register for ingress authentication",
            inference=inference,
            configure_created=_configure_webhook_endpoint(
                app, "ingress-auth-credential"
            ),
        )
        context_id = ContextId(run.context_id)
        report = await read_written_json_object(
            store_root, context_id, context="ingress authentication"
        )
        endpoint = report["endpoint"]
        runtime = host_server_state(app).services.runtime
        state = await view_context(runtime, context_id)
        binding = next(
            item
            for item in state.record.declarations.secret_bindings
            if item.name == endpoint["secret"]["name"]
        )
        secret = await stored_secret(
            build_test_secret_backend(store_root),
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=str(context_id),
                name=binding.name,
            ),
            binding.revision,
        )
        assert secret is not None
        body = b'{"event":"once"}'
        headers = {
            "content-type": "application/json",
            "x-webhook-signature": _hmac_header(body, secret),
            "x-webhook-delivery": "first-untrusted-id",
        }
        url = f"/ingress/v1/webhooks/{endpoint['endpoint_id']}"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://perdura.test"
        ) as http:
            first = await http.post(url, content=body, headers=headers)
            assert first.status_code == 200, first.text
            same_id = await http.post(url, content=body, headers=headers)
            assert same_id.status_code == 200, same_id.text

            def endpoint_delivery_count() -> int:
                return sum(
                    str(record.delivery.endpoint_id) == endpoint["endpoint_id"]
                    for record in runtime.state.webhooks.deliveries
                )

            assert endpoint_delivery_count() == 1
            headers["x-webhook-delivery"] = "altered-untrusted-id"
            replay = await http.post(url, content=body, headers=headers)
            assert replay.status_code == 200, replay.text
            assert endpoint_delivery_count() == 2
            del headers["x-webhook-delivery"]
            unkeyed = await http.post(url, content=body, headers=headers)
            assert unkeyed.status_code == 200, unkeyed.text
            assert endpoint_delivery_count() == 3
            malformed = await http.post(
                url,
                content=body,
                headers={
                    "content-type": "application/json",
                    "x-webhook-signature": b"\xff",
                },
            )
            assert malformed.status_code == 401, malformed.text

            def malformed_credential(self, binding, revision):
                return "\ud800"

            with monkeypatch.context() as invalid_configuration:
                invalid_configuration.setattr(
                    SecretOperationBackend, "resolve", malformed_credential
                )
                malformed_secret = await http.post(url, content=body, headers=headers)
                assert malformed_secret.status_code == 401, malformed_secret.text
            headers["x-webhook-signature"] = "invalid"
            for _ in range(18):
                refused = await http.post(url, content=body, headers=headers)
                assert refused.status_code == 401, refused.text

            def unexpected_secret_resolution(self, binding, revision):
                raise AssertionError("A throttled request reached secret resolution")

            with monkeypatch.context() as limited:
                limited.setattr(
                    SecretOperationBackend,
                    "resolve",
                    unexpected_secret_resolution,
                )
                refused = await http.post(url, content=body, headers=headers)
                assert refused.status_code == 429, refused.text
                challenge = await http.get(url, params={"challenge": "invalid"})
                assert challenge.status_code == 429, challenge.text
                headers["x-forwarded-for"] = "198.51.100.2"
                forwarded = await http.post(url, content=body, headers=headers)
                assert forwarded.status_code == 429, forwarded.text
            independent_body = b'{"event":"independent-peer"}'
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=("198.51.100.2", 1234)),
                base_url="http://perdura.test",
            ) as other_peer:
                accepted = await other_peer.post(
                    url,
                    content=independent_body,
                    headers={
                        "content-type": "application/json",
                        "x-webhook-signature": _hmac_header(independent_body, secret),
                    },
                )
                assert accepted.status_code == 200, accepted.text
            still_limited = await http.post(url, content=body, headers=headers)
            assert still_limited.status_code == 429, still_limited.text
    async with _open_host(store_root, monkeypatch, ()) as (app, _client, _inference):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://perdura.test"
        ) as http:
            headers["x-webhook-delivery"] = "after-restart-id"
            headers["x-webhook-signature"] = _hmac_header(body, secret)
            replay = await http.post(url, content=body, headers=headers)
            assert replay.status_code == 200, replay.text


@pytest.mark.anyio
@pytest.mark.parametrize("forbidden", ["secret", "endpoint"])
async def test_a_webhook_accepts_no_delivery_while_a_rule_forbids_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forbidden: str
) -> None:
    store_root = tmp_path / "instance"
    program = execute_python_turn(
        "Register a webhook endpoint.",
        'endpoint = await events.webhook.register("ruled", endpoint_id="ruled")\nreport = {"endpoint": endpoint}\n'
        + written_report_return(),
    )
    async with _open_host(store_root, monkeypatch, (program,)) as (
        app,
        client,
        inference,
    ):
        run = await execute_agent_program(
            client,
            "register an endpoint under a rule",
            inference=inference,
            configure_created=_configure_webhook_endpoint(app, "ruled"),
        )
        context_id = ContextId(run.context_id)
        report = await read_written_json_object(
            store_root, context_id, context="endpoint under a rule"
        )
        endpoint = report["endpoint"]
        runtime = host_server_state(app).services.runtime
        state = await view_context(runtime, context_id)
        binding = next(
            item
            for item in state.record.declarations.secret_bindings
            if item.name == endpoint["secret"]["name"]
        )
        secret = await stored_secret(
            build_test_secret_backend(store_root),
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.CONTEXT,
                owner_id=str(context_id),
                name=binding.name,
            ),
            binding.revision,
        )
        assert secret is not None
        owner = IMProfileOwner.context(context_id)
        rule = ObjectPermissionRuleDraft(
            object=secret_binding_object(
                LOCAL_INSTANCE_ID,
                SecretBindingMetadata(
                    name=binding.name,
                    owner=owner,
                    binding_identity=binding.binding_identity,
                ),
            )
            if forbidden == "secret"
            else WebhookEndpointPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                owner=owner,
                endpoint_identity=endpoint["endpoint_id"],
            ),
            level="none",
            lifetime=PermissionRuleLifetime.CONTINUING,
        )

        async def deliver(delivery: str) -> int:
            body = json.dumps({"delivery": delivery}).encode()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://perdura.test"
            ) as http:
                answered = await http.post(
                    f"/ingress/v1/webhooks/{endpoint['endpoint_id']}",
                    content=body,
                    headers={
                        "content-type": "application/json",
                        "x-webhook-signature": _hmac_header(body, secret),
                    },
                )
            return answered.status_code

        def received() -> int:
            return sum(
                str(record.delivery.endpoint_id) == endpoint["endpoint_id"]
                for record in runtime.state.webhooks.deliveries
            )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as operator:
            assert await deliver("allowed") == 200
            await patch_context_permission_rules(
                operator,
                str(context_id),
                PermissionRulesDraft(rules=(rule,)),
                idempotency_key="forbid",
            )
            assert await deliver("forbidden") == 403
            assert received() == 1
            await patch_context_permission_rules(
                operator,
                str(context_id),
                PermissionRulesDraft(),
                idempotency_key="lift",
            )
            assert await deliver("allowed-again") == 200
            assert received() == 2
