"""Claude Code server-side web-search executor (Anthropic Messages web_search).

Owns what is genuinely this route's own: how it authorizes -- the subscription
token, the Claude Code identity blocks, and the OAuth fingerprint headers.
Model and api_base are the same identity ``complete()`` uses. The Anthropic
Messages result collection is the protocol's, not this provider's, and lives in
``perdura.abi.plugin.provider_search`` where the API-key route calls the same
one. The web plugin injects an httpx client and consumes the returned rows.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

import anyio
import httpx
from anyio.to_thread import run_sync
from perdura.abi.json import validate_json_object_projection
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    ProviderModelMetadata,
)
from perdura.abi.plugin.provider_search import (
    ANTHROPIC_MESSAGES_WEB_SEARCH_MAX_USES,
    ANTHROPIC_MESSAGES_WEB_SEARCH_TOOL_TYPE,
    MaterializedProviderSearchCredentials,
    PreparedProviderSearchRoute,
    ProviderSearchError,
    ProviderSearchRequest,
    ProviderSearchRow,
    SearchStreamState,
    collect_anthropic_messages_web_search_event,
    parse_sse_json,
    rows_or_empty_error,
    search_status_error,
)
from perdura.abi.plugin.security import SecretMaskedError, secret_mask
from perdura.plugins.builtin.claude_code_provider.credentials import (
    ANTHROPIC_API_VERSION,
    ANTHROPIC_MESSAGES_URL,
    ANTHROPIC_OAUTH_BETA,
    ClaudeCodeCredentialResolver,
    claude_code_fingerprint_headers,
    claude_code_request_credentials,
    claude_code_system_blocks,
    resolve_claude_code_token,
)
from perdura.plugins.network_httpx import host_configured_client
from perdura.plugins.provider_http import mask_search_rows, read_replacement_credentials

_SEARCH_MAX_TOKENS = 4096
_SEARCH_INSTRUCTION = (
    "Search the web for the user's query using the web_search tool and report "
    "the most relevant results. Do not answer from prior knowledge without "
    "searching first."
)


def _require_search_model(request: ProviderSearchRequest) -> str:
    model = request.model.strip()
    if not model:
        raise ProviderSearchError(
            "Claude Code model unavailable for provider web search.",
            retryable=False,
        )
    return model


def _claude_messages_url(api_base: str | None) -> str:
    if api_base:
        return api_base
    return ANTHROPIC_MESSAGES_URL


def prepare_claude_code_search_route(
    config: ProviderModelMetadata,
) -> PreparedProviderSearchRoute:
    """Freeze the provider's actual Messages endpoint without reading a login."""

    endpoint = _claude_messages_url(config.api_base)
    return PreparedProviderSearchRoute(
        model=config.model_name,
        api_base=endpoint,
        endpoint_identity=endpoint,
    )


async def prepare_claude_code_search_credentials(
    config: ProviderModelMetadata,
    *,
    credentials: ClaudeCodeCredentialResolver,
) -> MaterializedProviderSearchCredentials:
    """Bind one Host reading to an admitted attempt and its resolver owner."""

    auth_file = config.args.get("auth_file")
    if auth_file is not None and (not isinstance(auth_file, str) or auth_file.strip()):
        raise ProviderSearchError(
            "Explicit Claude auth files require File preparation", retryable=False
        )
    route = prepare_claude_code_search_route(config)
    try:
        token = await run_sync(credentials.resolve_access_token, abandon_on_cancel=True)
    except Exception:
        raise ProviderSearchError(
            "Claude Host subscription credential is unavailable", retryable=False
        ) from None
    if not token:
        raise ProviderSearchError(
            "Claude Host subscription credential is unavailable", retryable=True
        )

    async def invoke(request: ProviderSearchRequest) -> tuple[ProviderSearchRow, ...]:
        if (
            (request.model, request.api_base) != (route.model, route.api_base)
            or request.auth_file is not None
            or request.api_key is not None
        ):
            raise ProviderSearchError(
                "Prepared Claude search route changed", retryable=False
            )
        return await claude_code_search_with_token(
            request,
            token=token,
            invalidate=credentials.invalidate,
            resolve=credentials.resolve_access_token,
        )

    return MaterializedProviderSearchCredentials(
        executor=invoke,
        mask=secret_mask(claude_code_request_credentials(token)),
    )


async def claude_code_search(
    request: ProviderSearchRequest,
    *,
    credentials: ClaudeCodeCredentialResolver | None = None,
) -> tuple[ProviderSearchRow, ...]:
    token_reader = (
        credentials.resolve_access_token
        if credentials is not None
        else resolve_claude_code_token
    )
    resolve = (
        partial(token_reader, request.auth_file)
        if request.auth_file is not None
        else token_reader
    )
    try:
        token = await run_sync(resolve, abandon_on_cancel=True)
    except RuntimeError as exc:
        raise ProviderSearchError(str(exc), retryable=False) from exc
    if not token:
        raise ProviderSearchError(
            "Claude Code subscription token unavailable. Log in via `claude login`.",
            retryable=True,
        )
    return await claude_code_search_with_token(
        request,
        token=token,
        invalidate=credentials.invalidate if credentials is not None else None,
        resolve=resolve,
    )


async def claude_code_search_with_token(
    request: ProviderSearchRequest,
    *,
    token: str,
    invalidate: Callable[[str], None] | None = None,
    resolve: Callable[[], str | None] | None = None,
) -> tuple[ProviderSearchRow, ...]:
    """Search with a materialized token and its admitted replacement source."""

    if not token:
        raise ProviderSearchError(
            "Claude Code subscription token unavailable. Log in via `claude login`.",
            retryable=True,
        )
    model = _require_search_model(request)
    payload = validate_json_object_projection(
        {
            "model": model,
            "max_tokens": _SEARCH_MAX_TOKENS,
            "stream": True,
            "system": claude_code_system_blocks(_SEARCH_INSTRUCTION),
            "messages": [{"role": "user", "content": request.query}],
            "tools": [
                {
                    "type": ANTHROPIC_MESSAGES_WEB_SEARCH_TOOL_TYPE,
                    "name": "web_search",
                    "max_uses": ANTHROPIC_MESSAGES_WEB_SEARCH_MAX_USES,
                }
            ],
        },
        location="claude_code_search payload",
    )
    headers = {
        "anthropic-version": ANTHROPIC_API_VERSION,
        "anthropic-beta": ANTHROPIC_OAUTH_BETA,
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        **claude_code_fingerprint_headers(),
    }
    state = SearchStreamState()
    endpoint = _claude_messages_url(request.api_base)
    carried = claude_code_request_credentials(token)
    resent = False
    while True:
        timeout = (
            None
            if request.deadline is None
            else request.deadline.transport_timeout_seconds(anyio.current_time())
        )
        if timeout is not None and timeout <= 0:
            raise TimeoutError("Claude Code web search operation deadline expired")
        with anyio.fail_after(timeout):
            try:
                async with host_configured_client(
                    request.egress, endpoint, timeout_seconds=timeout
                ) as client:
                    async with client.stream(
                        "POST",
                        endpoint,
                        headers={**headers, "Authorization": f"Bearer {token}"},
                        json=payload,
                    ) as response:
                        if response.status_code >= 400:
                            raise search_status_error(
                                query=request.query,
                                num=request.num_results,
                                status_code=response.status_code,
                                body=await response.aread(),
                                credentials=carried,
                            )
                        async for line in response.aiter_lines():
                            event = parse_sse_json(line)
                            if event is not None:
                                collect_anthropic_messages_web_search_event(
                                    event, state
                                )
                                if state.finished:
                                    break
            except ProviderSearchError as error:
                if error.status_code not in CREDENTIAL_REJECTED_STATUS_CODES:
                    raise
                if invalidate is not None:
                    await run_sync(invalidate, token)
                if resent or resolve is None:
                    raise
                if request.admit_credential_resend is not None:
                    await request.admit_credential_resend()
                renewed = await run_sync(
                    partial(
                        read_replacement_credentials,
                        resolve,
                        token,
                        access_token=lambda value: value,
                    ),
                    abandon_on_cancel=True,
                )
                if renewed is None:
                    raise
                token = renewed
                carried = (*carried, *claude_code_request_credentials(token))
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
    "claude_code_search",
    "claude_code_search_with_token",
    "prepare_claude_code_search_credentials",
    "prepare_claude_code_search_route",
]
