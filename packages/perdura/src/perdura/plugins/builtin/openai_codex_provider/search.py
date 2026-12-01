"""OpenAI Codex server-side web-search executor (Codex Responses web_search).

Owns the Codex Responses web_search transport: the account headers, the
token, and the SSE parsing. Model and api_base are the same identity
``complete()`` uses. The web plugin injects an httpx client and consumes the
returned rows.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

import anyio
import httpx
from anyio.to_thread import run_sync
from perdura.abi.json import JsonObject
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    ProviderModelMetadata,
)
from perdura.abi.plugin.provider_search import (
    RESPONSES_WEB_SEARCH_INCLUDE,
    RESPONSES_WEB_SEARCH_INCLUDE_WITHOUT_RESULTS,
    MaterializedProviderSearchCredentials,
    PreparedProviderSearchRoute,
    ProviderSearchError,
    ProviderSearchRequest,
    ProviderSearchRow,
    SearchStreamState,
    collect_responses_web_search_event,
    is_search_request_refusal,
    parse_sse_json,
    rows_or_empty_error,
    search_status_error,
)
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    CodexCredentials,
    codex_request_credentials,
    read_replacement_codex_credentials,
    resolve_codex_api_base,
    resolve_codex_credentials,
)
from perdura.plugins.network_httpx import host_configured_client
from perdura.plugins.provider_http import mask_search_rows


def prepare_openai_codex_search_route(
    config: ProviderModelMetadata,
) -> PreparedProviderSearchRoute:
    """Freeze the same public route used by the Codex search transport."""

    base = resolve_codex_api_base(config.api_base)
    return PreparedProviderSearchRoute(
        model=config.model_name,
        api_base=base,
        endpoint_identity=f"{base.rstrip('/')}/responses",
    )


async def prepare_openai_codex_search_credentials(
    config: ProviderModelMetadata,
) -> MaterializedProviderSearchCredentials:
    """Read the selected Host default once for an already admitted attempt."""

    auth_file = config.args.get("auth_file")
    if auth_file is not None and (not isinstance(auth_file, str) or auth_file.strip()):
        raise ProviderSearchError(
            "Explicit Codex auth files require File preparation", retryable=False
        )
    route = prepare_openai_codex_search_route(config)
    try:
        credentials = await run_sync(resolve_codex_credentials)
    except Exception:
        raise ProviderSearchError(
            "Codex Host subscription credential is unavailable", retryable=False
        ) from None
    if not credentials.access_token:
        raise ProviderSearchError(
            "Codex Host subscription credential is unavailable", retryable=True
        )

    async def invoke(request: ProviderSearchRequest) -> tuple[ProviderSearchRow, ...]:
        if (
            (request.model, request.api_base) != (route.model, route.api_base)
            or request.auth_file is not None
            or request.api_key is not None
        ):
            raise ProviderSearchError(
                "Prepared Codex search route changed", retryable=False
            )
        return await openai_codex_search_with_credentials(
            request, credentials=credentials, resolve=resolve_codex_credentials
        )

    return MaterializedProviderSearchCredentials(
        executor=invoke,
        mask=secret_mask(
            codex_request_credentials(credentials.access_token, credentials.account_id)
        ),
    )


def _require_search_model(request: ProviderSearchRequest) -> str:
    model = request.model.strip()
    if not model:
        raise ProviderSearchError(
            "Codex model unavailable for provider web search.",
            retryable=False,
        )
    return model


async def openai_codex_search(
    request: ProviderSearchRequest,
) -> tuple[ProviderSearchRow, ...]:
    resolve = partial(resolve_codex_credentials, request.auth_file)
    try:
        credentials = await run_sync(resolve)
    except (RuntimeError, OSError) as exc:
        raise ProviderSearchError(
            "Codex selected login is unavailable.", retryable=False
        ) from exc
    return await openai_codex_search_with_credentials(
        request, credentials=credentials, resolve=resolve
    )


async def openai_codex_search_with_credentials(
    request: ProviderSearchRequest,
    *,
    credentials: CodexCredentials,
    resolve: Callable[[], CodexCredentials] | None = None,
) -> tuple[ProviderSearchRow, ...]:
    """Search with a materialized login and its admitted replacement source."""

    token = credentials.access_token
    if not token:
        raise ProviderSearchError(
            "Codex subscription token unavailable. Run `codex login`.",
            retryable=True,
        )
    model = _require_search_model(request)
    payload: JsonObject = {
        "model": model,
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": request.query}]}
        ],
        "stream": True,
        "store": False,
        "tools": [{"type": "web_search"}],
        "tool_choice": "required",
    }
    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": "Perdura",
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
    }
    state = SearchStreamState()
    endpoint = f"{resolve_codex_api_base(request.api_base).rstrip('/')}/responses"
    operation_timeout = (
        None
        if request.deadline is None
        else request.deadline.transport_timeout_seconds(anyio.current_time())
    )
    if operation_timeout is not None and operation_timeout <= 0.0:
        raise TimeoutError("Codex web search operation deadline expired")
    carried = codex_request_credentials(token, credentials.account_id)
    resent = False
    include = RESPONSES_WEB_SEARCH_INCLUDE
    with anyio.fail_after(operation_timeout):
        async with host_configured_client(
            request.egress, endpoint, timeout_seconds=operation_timeout
        ) as client:
            while True:
                attempt_headers = {**headers, "Authorization": f"Bearer {token}"}
                if credentials.account_id:
                    attempt_headers["ChatGPT-Account-Id"] = credentials.account_id
                try:
                    async with client.stream(
                        "POST",
                        endpoint,
                        headers=attempt_headers,
                        json={**payload, "include": list(include)},
                    ) as response:
                        if response.status_code >= 400:
                            body = await response.aread()
                            if (
                                include == RESPONSES_WEB_SEARCH_INCLUDE
                                and is_search_request_refusal(response.status_code)
                            ):
                                include = RESPONSES_WEB_SEARCH_INCLUDE_WITHOUT_RESULTS
                                continue
                            raise search_status_error(
                                query=request.query,
                                num=request.num_results,
                                status_code=response.status_code,
                                body=body,
                                credentials=carried,
                            )
                        async for line in response.aiter_lines():
                            event = parse_sse_json(line)
                            if event is not None:
                                collect_responses_web_search_event(event, state)
                                if state.finished:
                                    break
                except ProviderSearchError as error:
                    if (
                        error.status_code not in CREDENTIAL_REJECTED_STATUS_CODES
                        or resent
                        or resolve is None
                    ):
                        raise
                    if request.admit_credential_resend is not None:
                        await request.admit_credential_resend()
                    renewed = await run_sync(
                        read_replacement_codex_credentials,
                        resolve,
                        token,
                        abandon_on_cancel=True,
                    )
                    if renewed is None or renewed.access_token is None:
                        raise
                    credentials = renewed
                    token = renewed.access_token
                    carried = (
                        *carried,
                        *codex_request_credentials(token, renewed.account_id),
                    )
                    resent = True
                except httpx.HTTPError as error:
                    if resent:
                        raise SecretMaskedError(error, secret_mask(carried)) from None
                    raise
                else:
                    break
    rows = rows_or_empty_error(
        query=request.query,
        num=request.num_results,
        state=state,
        credentials=carried,
    )
    return mask_search_rows(rows, secret_mask(carried)) if resent else rows


__all__ = [
    "openai_codex_search",
    "openai_codex_search_with_credentials",
    "prepare_openai_codex_search_credentials",
    "prepare_openai_codex_search_route",
]
