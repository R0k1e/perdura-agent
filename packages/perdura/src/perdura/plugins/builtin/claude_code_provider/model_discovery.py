"""Dynamic model discovery for the Claude Code subscription provider.

Queries the Anthropic ``/v1/models`` endpoint with the subscription OAuth token
to list the models the account can actually call, including each model's
supported reasoning-effort levels. Discovery failures return an unavailable empty
with an error message; the model list is not hard-coded because the subscription
catalog is provider-owned and can change independently of Perdura releases.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

import httpx
from loguru import logger
from perdura.abi.json import is_string_object_mapping
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    ModelListSource,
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
from perdura.plugins.network_httpx import (
    host_configured_blocking_client,
)
from perdura.plugins.provider_http import (
    get_with_reloaded_credentials,
    read_replacement_credentials,
)

_ALL_EFFORTS: tuple[ReasoningEffort, ...] = (
    ReasoningEffort.LOW,
    ReasoningEffort.MEDIUM,
    ReasoningEffort.HIGH,
    ReasoningEffort.XHIGH,
    ReasoningEffort.MAX,
)


def _require_object(value: object, *, location: str) -> dict[str, object]:
    if not is_string_object_mapping(value):
        raise ValueError(
            f"{location}: expected a string-keyed object; "
            f"actual_type={type(value).__name__!r} value={value!r}"
        )
    return dict(value)


def _require_object_list(value: object, *, location: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise ValueError(
            f"{location}: expected a list; actual_type={type(value).__name__!r}"
        )
    return [
        _require_object(item, location=f"{location}[{index}]")
        for index, item in enumerate(value)
    ]


def _parse_supported_efforts(
    capabilities: dict[str, object],
) -> tuple[ReasoningEffort, ...]:
    effort_section = capabilities.get("effort")
    if effort_section is None:
        return ()
    normalized_effort = _require_object(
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
        level_config = _require_object(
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
    for entry in _require_object_list(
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
                    _require_object(
                        entry.get("capabilities"),
                        location="parse_models_payload.data[].capabilities",
                    )
                    if entry.get("capabilities") is not None
                    else {}
                ),
            )
        )
    return tuple(options)


def _unavailable(error: str, error_code: ProviderErrorCode) -> ProviderModelListResult:
    return ProviderModelListResult(
        models=(),
        source=ModelListSource.UNAVAILABLE,
        error=error,
        error_code=error_code,
    )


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
    token = resolve()
    if token is None:
        return _unavailable(
            "Claude Code subscription token unavailable. Log in via `claude login`, "
            "then refresh.",
            ProviderErrorCode.INVALID_CONFIGURATION,
        )
    headers = {
        "anthropic-version": ANTHROPIC_API_VERSION,
        "anthropic-beta": ANTHROPIC_OAUTH_BETA,
        "Accept": "application/json",
        **claude_code_fingerprint_headers(),
    }
    try:
        with host_configured_blocking_client(
            egress, ANTHROPIC_MODELS_URL, headers=headers
        ) as client:

            def send(access_token: str) -> httpx.Response:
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

            def replacement(rejected: str) -> str | None:
                return read_replacement_credentials(
                    resolve,
                    rejected,
                    access_token=lambda value: value,
                )

            response, _ = get_with_reloaded_credentials(send, token, replacement)
    except httpx.HTTPError as exc:
        logger.warning("Claude Code model discovery request failed: {}", exc)
        return _unavailable(
            f"Model discovery request failed: {exc}",
            ProviderErrorCode.TRANSPORT_FAILED,
        )
    if response.status_code >= 400:
        if response.status_code in CREDENTIAL_REJECTED_STATUS_CODES:
            return _unavailable(
                "Claude Code subscription login is not authorized for model "
                "discovery. Refresh the local Claude Code login, then retry.",
                ProviderErrorCode.AUTHENTICATION_FAILED,
            )
        return _unavailable(
            f"Model discovery failed: HTTP {response.status_code} from {ANTHROPIC_MODELS_URL}",
            ProviderErrorCode.UNAVAILABLE,
        )
    try:
        payload_raw = json.loads(response.text)
    except json.JSONDecodeError as exc:
        return _unavailable(
            f"Model discovery returned invalid JSON: {exc}",
            ProviderErrorCode.INVALID_RESPONSE,
        )
    if not is_string_object_mapping(payload_raw):
        return _unavailable(
            "Model discovery returned an unexpected payload shape.",
            ProviderErrorCode.INVALID_RESPONSE,
        )
    try:
        models = parse_models_payload(dict(payload_raw))
    except ValueError as exc:
        return _unavailable(
            f"Model discovery returned an invalid payload: {exc}",
            ProviderErrorCode.INVALID_RESPONSE,
        )
    if not models:
        return _unavailable(
            "Model discovery returned no models.",
            ProviderErrorCode.UNAVAILABLE,
        )
    return ProviderModelListResult(models=models, source=ModelListSource.DYNAMIC)


__all__ = [
    "list_claude_code_models",
    "parse_models_payload",
]
