"""HTTP work the provider modules share beside inference: sign-in, model lists."""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from time import time

import httpx
from anyio.to_thread import run_sync
from loguru import logger
from perdura.abi.json import is_string_object_mapping
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    ModelListSource,
    ProviderAuthReadiness,
    ProviderAuthState,
    ProviderErrorCode,
    ProviderLoginStatus,
    ProviderModelListResult,
    ProviderModelMetadata,
    ProviderModelOption,
)
from perdura.abi.plugin.provider_search import (
    MaterializedProviderSearchCredentials,
    PreparedProviderSearchRoute,
    ProviderSearchError,
    ProviderSearchRequest,
    ProviderSearchRow,
)
from perdura.abi.plugin.security import SecretMask, secret_mask
from perdura.plugins.network_httpx import host_configured_blocking_client


def mask_search_rows(
    rows: tuple[ProviderSearchRow, ...], mask: SecretMask
) -> tuple[ProviderSearchRow, ...]:
    """Mask values carried on a resend that the original credential mask lacks."""
    return tuple(
        replace(
            row,
            title=mask.text(row.title),
            url=mask.text(row.url),
            snippet=None if row.snippet is None else mask.text(row.snippet),
        )
        for row in rows
    )


def require_search_model(request: ProviderSearchRequest, *, provider: str) -> str:
    model = request.model.strip()
    if not model:
        raise ProviderSearchError(
            f"{provider} model unavailable for provider web search.", retryable=False
        )
    return model


async def materialize_host_search_login[Login](
    config: ProviderModelMetadata,
    route: PreparedProviderSearchRoute,
    *,
    provider: str,
    read: Callable[[], Login],
    access_token: Callable[[Login], str | None],
    carried: Callable[[Login], tuple[str, ...]],
    search: Callable[
        [ProviderSearchRequest, Login], Awaitable[tuple[ProviderSearchRow, ...]]
    ],
) -> MaterializedProviderSearchCredentials:
    """Read the Host's own login once and bind it to one admitted attempt."""
    auth_file = config.args.get("auth_file")
    if auth_file is not None and (not isinstance(auth_file, str) or auth_file.strip()):
        raise ProviderSearchError(
            f"Explicit {provider} auth files require File preparation", retryable=False
        )
    unavailable = f"{provider} Host subscription credential is unavailable"
    try:
        login = await run_sync(read, abandon_on_cancel=True)
    except Exception:
        raise ProviderSearchError(unavailable, retryable=False) from None
    if not access_token(login):
        raise ProviderSearchError(unavailable, retryable=True)

    async def invoke(request: ProviderSearchRequest) -> tuple[ProviderSearchRow, ...]:
        if (
            (request.model, request.api_base) != (route.model, route.api_base)
            or request.auth_file is not None
            or request.api_key is not None
        ):
            raise ProviderSearchError(
                f"Prepared {provider} search route changed", retryable=False
            )
        return await search(request, login)

    return MaterializedProviderSearchCredentials(
        executor=invoke, mask=secret_mask(carried(login))
    )


def read_replacement_credentials[Credentials](
    resolve: Callable[[], Credentials],
    rejected_token: str,
    *,
    access_token: Callable[[Credentials], str | None],
) -> Credentials | None:
    """Reread a borrowed sign-in, preserving the refusal if no replacement exists."""
    try:
        credentials = resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    token = access_token(credentials)
    return credentials if token and token != rejected_token else None


def get_with_reloaded_credentials[Credentials](
    send: Callable[[Credentials], httpx.Response],
    credentials: Credentials,
    replacement: Callable[[Credentials], Credentials | None],
) -> tuple[httpx.Response, Credentials]:
    """Resend a subscription GET once when the sign-in supplies a different token."""
    response = send(credentials)
    if response.status_code in CREDENTIAL_REJECTED_STATUS_CODES:
        renewed = replacement(credentials)
        if renewed is not None:
            return send(renewed), renewed
    return response, credentials


SUBSCRIPTION_LOGIN_STATUS = {
    ProviderAuthReadiness.READY: ProviderLoginStatus.LOGGED_IN,
    ProviderAuthReadiness.MISSING: ProviderLoginStatus.LOGGED_OUT,
    ProviderAuthReadiness.UNKNOWN: ProviderLoginStatus.UNKNOWN,
}


def subscription_auth_state(
    read_token: Callable[[Path | None], str | None],
    auth_file: str | None,
    *,
    missing: str,
) -> ProviderAuthState:
    """Whether the token chain a request uses can produce a token now."""
    try:
        token = read_token(Path(auth_file).expanduser() if auth_file else None)
    except RuntimeError as exc:
        # Boundary: a configured auth_file that cannot be read is a probe
        # failure, not a crash. Surface the reason to the diagnostics layer.
        return ProviderAuthState(
            readiness=ProviderAuthReadiness.MISSING, message=str(exc)
        )
    except OSError as exc:
        return ProviderAuthState(
            readiness=ProviderAuthReadiness.UNKNOWN,
            message=f"The sign-in cannot be read: {exc}",
        )
    if token:
        return ProviderAuthState(readiness=ProviderAuthReadiness.READY)
    return ProviderAuthState(readiness=ProviderAuthReadiness.MISSING, message=missing)


def require_object(value: object, *, location: str) -> dict[str, object]:
    if not is_string_object_mapping(value):
        raise ValueError(
            f"{location}: expected a string-keyed object; "
            f"actual_type={type(value).__name__!r} value={value!r}"
        )
    return dict(value)


def require_object_list(value: object, *, location: str) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise ValueError(
            f"{location}: expected a list; actual_type={type(value).__name__!r}"
        )
    return [
        require_object(item, location=f"{location}[{index}]")
        for index, item in enumerate(value)
    ]


def models_unavailable(
    error: str, error_code: ProviderErrorCode
) -> ProviderModelListResult:
    return ProviderModelListResult(
        models=(),
        source=ModelListSource.UNAVAILABLE,
        error=error,
        error_code=error_code,
    )


def list_subscription_models[Credentials](
    egress: HostConfiguredEgressFactory,
    url: str,
    *,
    provider: str,
    headers: dict[str, str],
    send: Callable[[httpx.Client, Credentials], httpx.Response],
    credentials: Credentials,
    replacement: Callable[[Credentials], Credentials | None],
    parse: Callable[[dict[str, object]], tuple[ProviderModelOption, ...]],
    unauthorized: str,
    refused_by: str = "",
) -> ProviderModelListResult:
    """Read the account's own model list, or state why there is none.

    The list is never padded with built-in names, so an operator is never shown
    a catalog that was not retrieved.
    """
    try:
        with host_configured_blocking_client(egress, url, headers=headers) as client:
            response, _ = get_with_reloaded_credentials(
                partial(send, client), credentials, replacement
            )
    except httpx.HTTPError as exc:
        logger.warning("{} model discovery request failed: {}", provider, exc)
        return models_unavailable(
            f"Model discovery request failed: {exc}",
            ProviderErrorCode.TRANSPORT_FAILED,
        )
    if response.status_code in CREDENTIAL_REJECTED_STATUS_CODES:
        return models_unavailable(unauthorized, ProviderErrorCode.AUTHENTICATION_FAILED)
    if response.status_code >= 400:
        return models_unavailable(
            f"Model discovery failed: HTTP {response.status_code}{refused_by}",
            ProviderErrorCode.UNAVAILABLE,
        )
    try:
        payload = json.loads(response.text)
    except json.JSONDecodeError as exc:
        return models_unavailable(
            f"Model discovery returned invalid JSON: {exc}",
            ProviderErrorCode.INVALID_RESPONSE,
        )
    if not is_string_object_mapping(payload):
        return models_unavailable(
            "Model discovery returned an unexpected payload shape.",
            ProviderErrorCode.INVALID_RESPONSE,
        )
    try:
        models = parse(dict(payload))
    except ValueError as exc:
        return models_unavailable(
            f"Model discovery returned an invalid payload: {exc}",
            ProviderErrorCode.INVALID_RESPONSE,
        )
    if not models:
        return models_unavailable(
            "Model discovery returned no models.", ProviderErrorCode.UNAVAILABLE
        )
    return ProviderModelListResult(models=models, source=ModelListSource.DYNAMIC)


def retry_after_seconds(value: str | None, *, now: float | None = None) -> float | None:
    """Read Retry-After delta seconds or an HTTP date without inventing a delay."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = max(0.0, date.timestamp() - (time() if now is None else now))
        except (ValueError, TypeError, OverflowError):
            return None
    if not math.isfinite(seconds) or seconds < 0.0:
        return None
    return seconds
