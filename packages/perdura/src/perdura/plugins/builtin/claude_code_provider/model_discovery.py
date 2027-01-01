"""Dynamic model discovery for the Claude Code subscription provider.

Queries the Anthropic ``/v1/models`` endpoint with the subscription OAuth token
to list the models the account can actually call, including each model's
supported reasoning-effort levels. Discovery failures return an unavailable empty
with an error message; the model list is not hard-coded because the subscription
catalog is provider-owned and can change independently of Perdura releases.
"""

from __future__ import annotations

from collections.abc import Mapping

import httpx
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    ProviderErrorCode,
    ProviderModelListRequest,
    ProviderModelListResult,
    ProviderModelOption,
    ReasoningEffort,
)
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ClaudeCodeCredentialResolver,
    claude_code_fingerprint_headers,
    resolve_claude_code_token,
)
from perdura.plugins.builtin.claude_code_provider.service import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MODELS_URL,
    ANTHROPIC_OAUTH_BETA,
)
from perdura.plugins.provider_http import (
    list_subscription_models,
    models_unavailable,
    read_replacement_credentials,
    require_object,
    require_object_list,
)

_ALL_EFFORTS: tuple[ReasoningEffort, ...] = (
    ReasoningEffort.LOW,
    ReasoningEffort.MEDIUM,
    ReasoningEffort.HIGH,
    ReasoningEffort.XHIGH,
    ReasoningEffort.MAX,
)


def _parse_supported_efforts(
    capabilities: dict[str, object],
) -> tuple[ReasoningEffort, ...]:
    effort_section = capabilities.get("effort")
    if effort_section is None:
        return ()
    normalized_effort = require_object(
        effort_section,
        location="parse_models_payload.capabilities.effort",
    )
    if normalized_effort.get("supported") is not True:
        return ()
    levels: list[ReasoningEffort] = []
    for level in _ALL_EFFORTS:
        raw_level = normalized_effort.get(level.value)
        if raw_level is None:
            continue
        level_config = require_object(
            raw_level,
            location=f"parse_models_payload.capabilities.effort.{level.value}",
        )
        if level_config.get("supported") is True:
            levels.append(level)
    return tuple(levels)


def _output_tokens(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("Model max_tokens must be a positive integer")
    return value


def parse_models_payload(
    payload: Mapping[str, object],
) -> tuple[ProviderModelOption, ...]:
    """Parse an Anthropic ``/v1/models`` payload into model options (pure)."""
    options: list[ProviderModelOption] = []
    for entry in require_object_list(
        payload.get("data"),
        location="parse_models_payload.data",
    ):
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError(
                "parse_models_payload.data[].id: expected a non-empty string; "
                f"actual_value={model_id!r}"
            )
        display_raw = entry.get("display_name")
        display_name = display_raw.strip() if isinstance(display_raw, str) else ""
        options.append(
            ProviderModelOption(
                model_name=model_id.strip(),
                display_name=display_name,
                max_output_tokens=_output_tokens(entry.get("max_tokens")),
                supported_efforts=_parse_supported_efforts(
                    require_object(
                        entry.get("capabilities"),
                        location="parse_models_payload.data[].capabilities",
                    )
                    if entry.get("capabilities") is not None
                    else {}
                ),
            )
        )
    return tuple(options)


def list_claude_code_models(
    egress: HostConfiguredEgressFactory,
    request: ProviderModelListRequest,
    *,
    credentials: ClaudeCodeCredentialResolver | None = None,
) -> ProviderModelListResult:
    """Lister: query /v1/models live and report unavailable on failure."""
    del request
    resolve = (
        credentials.resolve_access_token
        if credentials is not None
        else resolve_claude_code_token
    )
    try:
        token = resolve()
    except OSError as exc:
        return models_unavailable(
            f"The Claude Code sign-in cannot be read: {exc}",
            ProviderErrorCode.UNAVAILABLE,
        )
    if token is None:
        return models_unavailable(
            "Claude Code subscription token unavailable. Log in via `claude login`, "
            "then refresh.",
            ProviderErrorCode.INVALID_CONFIGURATION,
        )

    def send(client: httpx.Client, access_token: str) -> httpx.Response:
        response = client.get(
            ANTHROPIC_MODELS_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if (
            credentials is not None
            and response.status_code in CREDENTIAL_REJECTED_STATUS_CODES
        ):
            credentials.invalidate(access_token)
        return response

    return list_subscription_models(
        egress,
        ANTHROPIC_MODELS_URL,
        provider="Claude Code",
        headers={
            "anthropic-version": ANTHROPIC_API_VERSION,
            "anthropic-beta": ANTHROPIC_OAUTH_BETA,
            "Accept": "application/json",
            **claude_code_fingerprint_headers(),
        },
        send=send,
        credentials=token,
        replacement=lambda rejected: read_replacement_credentials(
            resolve, rejected, access_token=lambda value: value
        ),
        parse=parse_models_payload,
        unauthorized=(
            "Claude Code subscription login is not authorized for model "
            "discovery. Refresh the local Claude Code login, then retry."
        ),
        refused_by=f" from {ANTHROPIC_MODELS_URL}",
    )


__all__ = [
    "list_claude_code_models",
    "parse_models_payload",
]
