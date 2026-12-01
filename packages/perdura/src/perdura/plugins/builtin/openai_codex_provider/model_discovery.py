"""Dynamic model discovery for the Codex subscription provider.

Queries the ChatGPT backend ``/wham/models`` endpoint (the same authenticated
namespace as Codex account usage) with the subscription token to list the models
the account can actually call, including each model's reasoning-effort levels.
Discovery failures return an unavailable empty result carrying the reason; the
model list is never padded with built-in names, so an operator is never shown a
catalog that was not actually retrieved.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from functools import partial
from pathlib import Path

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
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    CodexCredentials,
    default_codex_auth_file,
    read_replacement_codex_credentials,
    resolve_codex_api_base,
    resolve_codex_credentials,
)
from perdura.plugins.network_httpx import (
    host_configured_blocking_client,
)
from perdura.plugins.provider_http import get_with_reloaded_credentials

# Upper-bound sentinel: the endpoint gates models by the client's declared
# version, returning every generally-available model when the version is high
# enough. Perdura forwards prompts model-agnostically, so it can use any returned
# slug; claiming a high version simply avoids version-based filtering.
_CODEX_CLIENT_VERSION = "999.0.0"

_EFFORT_BY_VALUE: dict[str, ReasoningEffort] = {
    effort.value: effort for effort in ReasoningEffort
}


def _require_object_list(value: object, *, location: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise ValueError(
            f"{location}: expected a list; actual_type={type(value).__name__!r}"
        )
    normalized: list[dict[str, object]] = []
    for index, item in enumerate(value):
        if not is_string_object_mapping(item):
            raise ValueError(
                f"{location}[{index}]: expected a string-keyed object; "
                f"actual_type={type(item).__name__!r} value={item!r}"
            )
        normalized.append(dict(item))
    return normalized


def _codex_models_url(base_url: str) -> str:
    normalized = base_url.strip().rstrip("/")
    if normalized.endswith("/codex"):
        normalized = normalized[: -len("/codex")]
    if "/backend-api" in normalized:
        return f"{normalized}/wham/models"
    return f"{normalized}/api/codex/models"


def _parse_efforts(entry: dict[str, object]) -> tuple[ReasoningEffort, ...]:
    raw_levels = entry.get("supported_reasoning_levels")
    if raw_levels is None:
        return ()
    levels = [
        _EFFORT_BY_VALUE[value]
        for level in _require_object_list(
            raw_levels,
            location="parse_codex_models_payload.supported_reasoning_levels",
        )
        if isinstance((value := level.get("effort")), str) and value in _EFFORT_BY_VALUE
    ]
    return tuple(levels)


def parse_codex_models_payload(
    payload: Mapping[str, object],
) -> tuple[ProviderModelOption, ...]:
    """Parse a ChatGPT ``/wham/models`` payload into selectable model options.

    Keeps only models that are listed (``visibility == "list"``) and callable via
    the API (``supported_in_api is True``), in the backend's own ``priority``
    order, which puts the model Codex recommends first; a model without a
    priority follows in listed order.
    """
    options: list[tuple[float, ProviderModelOption]] = []
    for entry in _require_object_list(
        payload.get("models"),
        location="parse_codex_models_payload.models",
    ):
        if entry.get("visibility") != "list":
            continue
        if entry.get("supported_in_api") is not True:
            continue
        slug = entry.get("slug")
        if not isinstance(slug, str) or not slug.strip():
            raise ValueError(
                "parse_codex_models_payload.models[].slug: expected a non-empty "
                f"string; actual_value={slug!r}"
            )
        display_raw = entry.get("display_name")
        display_name = display_raw.strip() if isinstance(display_raw, str) else ""
        priority = entry.get("priority")
        options.append(
            (
                float(priority)
                if isinstance(priority, int) and not isinstance(priority, bool)
                else math.inf,
                ProviderModelOption(
                    model_name=slug.strip(),
                    display_name=display_name,
                    supported_efforts=_parse_efforts(entry),
                ),
            )
        )
    # A stable sort keeps the listed order among equal priorities.
    return tuple(option for _, option in sorted(options, key=lambda item: item[0]))


def _unavailable(error: str, error_code: ProviderErrorCode) -> ProviderModelListResult:
    return ProviderModelListResult(
        models=(),
        source=ModelListSource.UNAVAILABLE,
        error=error,
        error_code=error_code,
    )


def list_codex_models(
    egress: HostConfiguredEgressFactory,
    request: ProviderModelListRequest,
) -> ProviderModelListResult:
    """Lister: query the ChatGPT backend live and report unavailable on failure."""
    try:
        auth_file = (
            Path(request.auth_file).expanduser()
            if request.auth_file
            else default_codex_auth_file()
        )
        resolve = partial(resolve_codex_credentials, auth_file)
        credentials = resolve()
        access_token = credentials.access_token
        if not access_token:
            raise RuntimeError("Codex subscription auth file has no access token")
    except (OSError, RuntimeError, json.JSONDecodeError) as exc:
        return _unavailable(
            "Codex subscription credentials unavailable. Log in via "
            f"`codex login`, then refresh. ({exc})",
            ProviderErrorCode.INVALID_CONFIGURATION,
        )
    headers = {
        "Accept": "application/json",
        "User-Agent": "Perdura",
    }
    models_url = _codex_models_url(resolve_codex_api_base(None))
    try:
        with host_configured_blocking_client(
            egress, models_url, headers=headers
        ) as client:

            def send(login: CodexCredentials) -> httpx.Response:
                auth = {"Authorization": f"Bearer {login.access_token}"}
                if login.account_id:
                    auth["ChatGPT-Account-Id"] = login.account_id
                return client.get(
                    models_url,
                    params={"client_version": _CODEX_CLIENT_VERSION},
                    headers=auth,
                )

            response, _ = get_with_reloaded_credentials(
                send,
                credentials,
                lambda _: read_replacement_codex_credentials(resolve, access_token),
            )
    except httpx.HTTPError as exc:
        logger.warning("Codex model discovery request failed: {}", exc)
        return _unavailable(
            f"Model discovery request failed: {exc}",
            ProviderErrorCode.TRANSPORT_FAILED,
        )
    if response.status_code >= 400:
        if response.status_code in CREDENTIAL_REJECTED_STATUS_CODES:
            return _unavailable(
                "Codex subscription login is not authorized for model discovery. "
                "Refresh the local Codex login, then retry.",
                ProviderErrorCode.AUTHENTICATION_FAILED,
            )
        return _unavailable(
            f"Model discovery failed: HTTP {response.status_code}",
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
        models = parse_codex_models_payload(dict(payload_raw))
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


__all__ = ["list_codex_models", "parse_codex_models_payload"]
