from __future__ import annotations

import base64
import hashlib
import hmac
import json

import pytest
from perdura.abi.plugin.security import CREDENTIAL_MASK, redact_exact_json
from perdura.infra.transport.gateway.webhook import models
from perdura.infra.transport.gateway.webhook.ingress import (
    validate_webhook_ingress,
)
from perdura.infra.transport.gateway.webhook.models import (
    WebhookIngressError,
    WebhookIngressGuard,
)

_STRONG_WEBHOOK_SECRET = "perdura-webhook-secret-1"


def _body(payload: dict[str, object]) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _github_signature(body: bytes, secret: str) -> str:
    return (
        "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    )


def _plain_hmac_signature(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _line_signature(body: bytes, secret: str) -> str:
    return base64.b64encode(
        hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    ).decode("utf-8")


def test_perdura_webhook_ingress_accepts_github_signature() -> None:
    payload = _body({"action": "opened"})
    result = validate_webhook_ingress(
        endpoint_id="repo-main",
        body=payload,
        headers={
            "content-type": "application/json",
            "x-hub-signature-256": _github_signature(payload, _STRONG_WEBHOOK_SECRET),
        },
        entry={
            "auth": {"type": "github_signature", "secret": _STRONG_WEBHOOK_SECRET},
        },
        guard=WebhookIngressGuard(),
    )

    assert result.payload == {"action": "opened"}
    assert result.headers["x-hub-signature-256"].startswith("sha256=")


def test_perdura_webhook_ingress_accepts_generic_hmac_signature() -> None:
    payload = _body({"event": "generic"})
    result = validate_webhook_ingress(
        endpoint_id="generic-main",
        body=payload,
        headers={
            "content-type": "application/json",
            "x-webhook-signature": _plain_hmac_signature(
                payload, _STRONG_WEBHOOK_SECRET
            ),
        },
        entry={
            "auth": {"type": "hmac_sha256", "secret": _STRONG_WEBHOOK_SECRET},
        },
        guard=WebhookIngressGuard(),
    )

    assert result.payload == {"event": "generic"}
    assert result.headers["x-webhook-signature"]


def test_perdura_webhook_ingress_accepts_line_signature() -> None:
    payload = _body({"events": []})
    result = validate_webhook_ingress(
        endpoint_id="im-line-main",
        body=payload,
        headers={
            "content-type": "application/json",
            "x-line-signature": _line_signature(payload, "line-secret"),
        },
        entry={
            "auth": {"type": "line_signature", "secret": "line-secret"},
        },
        guard=WebhookIngressGuard(),
    )

    assert result.payload == {"events": []}


def test_perdura_webhook_ingress_accepts_bearer_token() -> None:
    result = validate_webhook_ingress(
        endpoint_id="ops",
        body=_body({"ok": True}),
        headers={
            "content-type": "application/json",
            "authorization": "Bearer token-1",
        },
        entry={"auth": {"type": "bearer_token", "token": "token-1"}},
        guard=WebhookIngressGuard(),
    )

    assert result.payload == {"ok": True}


def test_perdura_webhook_ingress_accepts_gitlab_token() -> None:
    result = validate_webhook_ingress(
        endpoint_id="gitlab-main",
        body=_body({"object_kind": "push"}),
        headers={
            "content-type": "application/json",
            "x-gitlab-token": "token-1",
        },
        entry={"auth": {"type": "gitlab_token", "token": "token-1"}},
        guard=WebhookIngressGuard(),
    )

    assert result.payload == {"object_kind": "push"}
    assert result.headers["x-gitlab-token"] == "token-1"


def test_perdura_webhook_ingress_accepts_telegram_secret_token() -> None:
    result = validate_webhook_ingress(
        endpoint_id="telegram-main",
        body=_body({"update_id": 1}),
        headers={
            "content-type": "application/json",
            "x-telegram-bot-api-secret-token": "telegram-token-1",
        },
        entry={"auth": {"type": "telegram_secret_token", "token": "telegram-token-1"}},
        guard=WebhookIngressGuard(),
    )

    assert result.payload == {"update_id": 1}
    assert result.headers["x-telegram-bot-api-secret-token"] == "telegram-token-1"


def test_perdura_webhook_ingress_rejects_invalid_telegram_secret_token() -> None:
    with pytest.raises(WebhookIngressError) as exc_info:
        validate_webhook_ingress(
            endpoint_id="telegram-main",
            body=_body({"update_id": 1}),
            headers={
                "content-type": "application/json",
                "x-telegram-bot-api-secret-token": "wrong-token",
            },
            entry={
                "auth": {
                    "type": "telegram_secret_token",
                    "token": "telegram-token-1",
                }
            },
            guard=WebhookIngressGuard(),
        )

    assert exc_info.value.status_code == 401


def test_perdura_webhook_ingress_accepts_msgraph_client_state_batch() -> None:
    result = validate_webhook_ingress(
        endpoint_id="msgraph-main",
        body=_body(
            {
                "value": [
                    {
                        "id": "notif-1",
                        "clientState": "client-state-1",
                    }
                ]
            }
        ),
        headers={"content-type": "application/json"},
        entry={
            "auth": {
                "type": "msgraph_client_state",
                "client_state": "client-state-1",
            }
        },
        guard=WebhookIngressGuard(),
    )

    assert result.payload["value"] == [
        {"id": "notif-1", "clientState": "client-state-1"}
    ]


def test_perdura_webhook_ingress_rejects_invalid_msgraph_client_state() -> None:
    with pytest.raises(WebhookIngressError) as exc_info:
        validate_webhook_ingress(
            endpoint_id="msgraph-main",
            body=_body(
                {
                    "value": [
                        {
                            "id": "notif-1",
                            "clientState": "wrong-state",
                        }
                    ]
                }
            ),
            headers={"content-type": "application/json"},
            entry={
                "auth": {
                    "type": "msgraph_client_state",
                    "client_state": "client-state-1",
                }
            },
            guard=WebhookIngressGuard(),
        )

    assert exc_info.value.status_code == 403


def test_perdura_webhook_ingress_deduplicates_msgraph_batch_items_by_id() -> None:
    result = validate_webhook_ingress(
        endpoint_id="msgraph-main",
        body=_body(
            {
                "value": [
                    {"id": "notif-1", "clientState": "client-state-1"},
                    {"id": "notif-1", "clientState": "client-state-1"},
                    {"clientState": "client-state-1", "resource": "no-id-1"},
                    {"clientState": "client-state-1", "resource": "no-id-1"},
                ]
            }
        ),
        headers={"content-type": "application/json"},
        entry={
            "auth": {
                "type": "msgraph_client_state",
                "client_state": "client-state-1",
            }
        },
        guard=WebhookIngressGuard(),
    )

    assert result.payload["value"] == [
        {"id": "notif-1", "clientState": "client-state-1"},
        {"clientState": "client-state-1", "resource": "no-id-1"},
        {"clientState": "client-state-1", "resource": "no-id-1"},
    ]


@pytest.mark.parametrize(
    "auth",
    [
        {"type": "github_signature", "secret": _STRONG_WEBHOOK_SECRET},
        {"type": "hmac_sha256", "secret": _STRONG_WEBHOOK_SECRET},
        {"type": "bearer_token", "token": "valid-token"},
        {"type": "msgraph_client_state", "client_state": "valid-state"},
    ],
)
def test_perdura_valid_signature_is_rate_limited(auth: dict[str, object]) -> None:
    guard = WebhookIngressGuard()
    auth_type = str(auth.get("type") or "")
    headers = {"content-type": "application/json"}
    if auth_type in {"github_signature", "hmac_sha256"}:
        payload = _body({"event": "push"})
        secret = str(auth.get("secret") or "")
        if auth_type == "github_signature":
            headers["x-hub-signature-256"] = _github_signature(payload, secret)
        else:
            headers["x-webhook-signature"] = _plain_hmac_signature(payload, secret)
    elif auth_type == "bearer_token":
        payload = _body({"event": "push"})
        headers["authorization"] = f"Bearer {auth.get('token', '')}"
    else:
        payload = _body(
            {
                "value": [
                    {"clientState": str(auth.get("client_state") or "")},
                ]
            }
        )
    entry: dict[str, object] = {
        "auth": auth,
        "rate_limit": 1,
    }

    validate_webhook_ingress(
        endpoint_id="repo-main",
        body=payload,
        headers=headers,
        entry=entry,
        guard=guard,
    )
    with pytest.raises(WebhookIngressError) as exc_info:
        validate_webhook_ingress(
            endpoint_id="repo-main",
            body=payload,
            headers=headers,
            entry=entry,
            guard=guard,
        )

    assert exc_info.value.status_code == 429


def test_perdura_invalid_signature_does_not_consume_rate_limit() -> None:
    guard = WebhookIngressGuard()
    payload = _body({"event": "push"})
    entry: dict[str, object] = {
        "auth": {
            "type": "github_signature",
            "secret": _STRONG_WEBHOOK_SECRET,
        },
        "rate_limit": 1,
    }
    invalid_headers = {
        "content-type": "application/json",
        "x-hub-signature-256": "sha256=invalid",
    }

    with pytest.raises(WebhookIngressError) as exc_info:
        validate_webhook_ingress(
            endpoint_id="repo-main",
            body=payload,
            headers=invalid_headers,
            entry=entry,
            guard=guard,
        )

    assert exc_info.value.status_code == 401

    result = validate_webhook_ingress(
        endpoint_id="repo-main",
        body=payload,
        headers={
            "content-type": "application/json",
            "x-hub-signature-256": _github_signature(payload, _STRONG_WEBHOOK_SECRET),
        },
        entry=entry,
        guard=guard,
    )

    assert result.payload == {"event": "push"}


@pytest.mark.parametrize(
    ("body", "expected_status"),
    [
        (b"[1, 2, 3]", 422),
        (b"{", 400),
    ],
)
def test_perdura_webhook_ingress_requires_json_object(
    body: bytes,
    expected_status: int,
) -> None:
    with pytest.raises(WebhookIngressError) as exc_info:
        validate_webhook_ingress(
            endpoint_id="ops",
            body=body,
            headers={"content-type": "application/json"},
            entry={"auth": {"type": "none"}},
            guard=WebhookIngressGuard(),
        )

    assert exc_info.value.status_code == expected_status


def test_perdura_webhook_ingress_requires_json_content_type() -> None:
    with pytest.raises(WebhookIngressError) as exc_info:
        validate_webhook_ingress(
            endpoint_id="ops",
            body=_body({"ok": True}),
            headers={"content-type": "text/plain"},
            entry={"auth": {"type": "none"}},
            guard=WebhookIngressGuard(),
        )

    assert exc_info.value.status_code == 415


def test_webhook_ingress_replaces_the_credential_in_the_committed_payload() -> None:
    secret = _STRONG_WEBHOOK_SECRET
    masked = redact_exact_json(
        {"echo": secret, "ok": True}, ((secret, CREDENTIAL_MASK),)
    )
    assert masked == {"echo": CREDENTIAL_MASK, "ok": True}


@pytest.mark.parametrize(
    "auth_type",
    [
        "github_signature",
        "hmac_sha256",
        "line_signature",
        "bearer_token",
        "gitlab_token",
        "telegram_secret_token",
    ],
)
@pytest.mark.parametrize(
    ("provided", "expected"),
    [("\u00e9", _STRONG_WEBHOOK_SECRET), ("invalid", "\ud800")],
)
def test_unicode_authentication_values_are_typed_refusals(
    auth_type: str, provided: str, expected: str
) -> None:
    with pytest.raises(WebhookIngressError) as refused:
        validate_webhook_ingress(
            endpoint_id="unicode",
            body=b"{}",
            headers={
                "content-type": "application/json",
                "authorization": provided,
                "x-hub-signature-256": provided,
                "x-webhook-signature": provided,
                "x-line-signature": provided,
                "x-gitlab-token": provided,
                "x-telegram-bot-api-secret-token": provided,
            },
            entry={
                "auth": {
                    "type": auth_type,
                    "secret": expected,
                    "token": expected,
                }
            },
            guard=WebhookIngressGuard(),
        )
    assert refused.value.status_code == 401


@pytest.mark.parametrize(
    "items",
    [[123], [{"clientState": "valid-state"}, None], [{"clientState": "\ud800"}]],
)
def test_msgraph_malformed_items_are_rejected(items: list[object]) -> None:
    with pytest.raises(WebhookIngressError) as refused:
        validate_webhook_ingress(
            endpoint_id="graph",
            body=_body({"value": items}),
            headers={"content-type": "application/json"},
            entry={
                "auth": {"type": "msgraph_client_state", "client_state": "valid-state"}
            },
            guard=WebhookIngressGuard(),
        )
    assert refused.value.status_code == 403


def test_failed_auth_window_is_bounded_and_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [10.0]
    monkeypatch.setattr(models, "monotonic", lambda: now[0])
    guard = WebhookIngressGuard()
    for _ in range(20):
        guard.check_failed_auth("endpoint", "peer")
        guard.record_failed_auth("endpoint", "peer")
    with pytest.raises(WebhookIngressError) as refused:
        guard.check_failed_auth("endpoint", "peer")
    assert refused.value.status_code == 429
    guard.check_failed_auth("endpoint", "another-peer")
    for index in range(4095):
        guard.record_failed_auth(str(index), "peer")
    with pytest.raises(WebhookIngressError) as capacity:
        guard.check_failed_auth("new-endpoint", "peer")
    assert capacity.value.status_code == 429
    now[0] = 70.0
    guard.check_failed_auth("endpoint", "peer")
    guard.check_failed_auth("new-endpoint", "peer")


def test_invalid_utf8_json_body_is_a_typed_refusal() -> None:
    with pytest.raises(WebhookIngressError) as refused:
        validate_webhook_ingress(
            endpoint_id="invalid-json",
            body=b'{"data":"\xff"}',
            headers={"content-type": "application/json"},
            entry={"auth": {"type": "none"}},
            guard=WebhookIngressGuard(),
        )
    assert refused.value.status_code == 400


def test_failed_auth_fixed_window_does_not_extend_on_later_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [10.0]
    monkeypatch.setattr(models, "monotonic", lambda: now[0])
    guard = WebhookIngressGuard()
    guard.record_failed_auth("endpoint", "peer")
    now[0] = 69.0
    for _ in range(19):
        guard.record_failed_auth("endpoint", "peer")
    now[0] = 70.0
    for _ in range(20):
        guard.check_failed_auth("endpoint", "peer")
        guard.record_failed_auth("endpoint", "peer")
    with pytest.raises(WebhookIngressError) as refused:
        guard.check_failed_auth("endpoint", "peer")
    assert refused.value.status_code == 429
