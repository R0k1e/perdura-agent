"""First-delivery webhook scheme rows mapping Agent names onto existing auth kinds.

Step D replaces the per-kind verifier functions with one table-driven
verifier and adds stripe, slack, standard, and set_secret. These rows are
the Agent-visible names and the sends text; verification still dispatches on
``WebhookAuthKind``.
"""

from __future__ import annotations

from perdura.abi.plugin.webhook import first_delivery_scheme_names
from perdura.kernel.instance.webhook_delivery_commands import WebhookAuthKind
from pydantic import BaseModel, ConfigDict, Field


class WebhookSchemeSends(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    header: str = Field(min_length=1)
    value: str = Field(min_length=1)


class WebhookSchemeRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    auth_kind: WebhookAuthKind
    sends: WebhookSchemeSends


_FIRST_DELIVERY_SCHEMES: tuple[WebhookSchemeRow, ...] = (
    WebhookSchemeRow(
        name="hmac",
        auth_kind=WebhookAuthKind.HMAC_SHA256,
        sends=WebhookSchemeSends(
            header="X-Webhook-Signature",
            value="hex HMAC-SHA256 of the raw body",
        ),
    ),
    WebhookSchemeRow(
        name="github",
        auth_kind=WebhookAuthKind.GITHUB_SIGNATURE,
        sends=WebhookSchemeSends(
            header="X-Hub-Signature-256",
            value="sha256=<hex HMAC-SHA256 of the raw body>",
        ),
    ),
    WebhookSchemeRow(
        name="gitlab",
        auth_kind=WebhookAuthKind.GITLAB_CREDENTIAL,
        sends=WebhookSchemeSends(
            header="X-Gitlab-Token",
            value="the shared token",
        ),
    ),
    WebhookSchemeRow(
        name="bearer",
        auth_kind=WebhookAuthKind.BEARER_CREDENTIAL,
        sends=WebhookSchemeSends(
            header="Authorization",
            value="Bearer <token>",
        ),
    ),
)

if tuple(row.name for row in _FIRST_DELIVERY_SCHEMES) != first_delivery_scheme_names():
    raise RuntimeError(
        "webhook scheme row names must match FIRST_DELIVERY_SCHEME_NAMES"
    )

_SCHEMES_BY_NAME: dict[str, WebhookSchemeRow] = {
    row.name: row for row in _FIRST_DELIVERY_SCHEMES
}


def webhook_scheme_row(name: str) -> WebhookSchemeRow | None:
    return _SCHEMES_BY_NAME.get(name)


__all__ = [
    "WebhookSchemeRow",
    "WebhookSchemeSends",
    "first_delivery_scheme_names",
    "webhook_scheme_row",
]
