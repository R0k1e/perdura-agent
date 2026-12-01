"""Validation helpers for webhook ingress."""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Callable

from perdura.infra.transport.gateway.webhook.constants import _WEAK_SECRET_VALUES
from perdura.infra.transport.gateway.webhook.models import WebhookIngressError

AuthValidator = Callable[[dict[str, object], dict[str, str], bytes], None]


def credentials_match(provided: str, expected: str) -> bool:
    try:
        return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def normalize_auth(entry: dict[str, object]) -> dict[str, object]:
    auth_raw = entry.get("auth")
    if isinstance(auth_raw, dict):
        return {str(key): value for key, value in auth_raw.items()}
    return {"type": "none"}


def _validate_webhook_auth_config(auth: dict[str, object]) -> None:
    auth_type = str(auth.get("type") or "none")
    if auth_type == "none":
        return
    if auth_type in {"github_signature", "hmac_sha256", "line_signature"}:
        secret = str(auth.get("secret") or "")
        if secret.strip().lower() in _WEAK_SECRET_VALUES:
            raise WebhookIngressError(
                500,
                (
                    "Invalid webhook endpoint config: auth type="
                    f"{auth_type!r} requires a strong secret"
                ),
            )
        return
    if auth_type in {"bearer_token", "gitlab_token", "telegram_secret_token"}:
        token = str(auth.get("token") or auth.get("secret") or "")
        if token.strip().lower() in _WEAK_SECRET_VALUES:
            raise WebhookIngressError(
                500,
                (
                    "Invalid webhook endpoint config: auth type="
                    f"{auth_type!r} requires a strong token"
                ),
            )
        return
    if auth_type == "msgraph_client_state":
        client_state = str(auth.get("client_state") or auth.get("secret") or "")
        if client_state.strip().lower() in _WEAK_SECRET_VALUES:
            raise WebhookIngressError(
                500,
                "Invalid webhook endpoint config: msgraph_client_state requires a strong client_state",
            )


def _expected_github_signature(body: bytes, secret: str) -> str:
    return (
        "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    )


def _expected_plain_hmac_signature(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _expected_line_signature(body: bytes, secret: str) -> str:
    return base64.b64encode(
        hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    ).decode("utf-8")


def _validate_none(
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    del auth, headers, body
    return None


def _validate_github_signature(
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    webhook_secret = str(auth.get("secret") or "")
    expected = _expected_github_signature(body, webhook_secret)
    if not credentials_match(headers.get("x-hub-signature-256", ""), expected):
        raise WebhookIngressError(401, "Invalid webhook signature")


def _validate_hmac_sha256(
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    webhook_secret = str(auth.get("secret") or "")
    expected_github = _expected_github_signature(body, webhook_secret)
    expected_plain = _expected_plain_hmac_signature(body, webhook_secret)
    github_signature = headers.get("x-hub-signature-256", "")
    webhook_signature = headers.get("x-webhook-signature", "")
    if credentials_match(github_signature, expected_github):
        return
    if credentials_match(webhook_signature, expected_plain):
        return
    raise WebhookIngressError(401, "Invalid webhook signature")


def _validate_line_signature(
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    webhook_secret = str(auth.get("secret") or "")
    expected = _expected_line_signature(body, webhook_secret)
    if not credentials_match(headers.get("x-line-signature", ""), expected):
        raise WebhookIngressError(401, "Invalid LINE signature")


def _validate_bearer_token(
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    del body
    expected = f"Bearer {auth.get('token') or ''!s}"
    if not credentials_match(headers.get("authorization", ""), expected):
        raise WebhookIngressError(401, "Invalid bearer token")


def _validate_gitlab_token(
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    del body
    expected = str(auth.get("token") or auth.get("secret") or "")
    if not credentials_match(headers.get("x-gitlab-token", ""), expected):
        raise WebhookIngressError(401, "Invalid GitLab webhook token")


def _validate_telegram_secret_token(
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    del body
    expected = str(auth.get("token") or auth.get("secret") or "")
    if not credentials_match(
        headers.get("x-telegram-bot-api-secret-token", ""), expected
    ):
        raise WebhookIngressError(
            401,
            "Invalid Telegram webhook secret token",
        )


def validate_auth(
    *,
    auth: dict[str, object],
    headers: dict[str, str],
    body: bytes,
) -> None:
    auth_type = str(auth.get("type") or "none")
    auth_checks: dict[str, AuthValidator] = {
        "github_signature": _validate_github_signature,
        "hmac_sha256": _validate_hmac_sha256,
        "line_signature": _validate_line_signature,
        "bearer_token": _validate_bearer_token,
        "gitlab_token": _validate_gitlab_token,
        "telegram_secret_token": _validate_telegram_secret_token,
        "msgraph_client_state": _validate_none,
        "none": _validate_none,
    }
    check = auth_checks.get(auth_type)
    if check is None:
        raise WebhookIngressError(
            400,
            f"Unsupported webhook auth type: endpoint auth type={auth_type!r}",
        )
    try:
        check(auth, headers, body)
    except UnicodeEncodeError as error:
        raise WebhookIngressError(401, "Invalid webhook credential encoding") from error


__all__ = ["_validate_webhook_auth_config", "normalize_auth", "validate_auth"]
