"""Keep every LiteLLM request on the endpoint its model is configured with.

LiteLLM chooses the host itself, from the model name, the request parameters
and the environment as well as from the API base, and sends the configured key
to the host it chose. No argument reports that choice, and some of its handlers
ignore a client the caller passes. What they all share is ``httpx``, so the
check stands there: a request hook on each client LiteLLM sends through, which
``httpx`` also runs for every redirect. Outside a LiteLLM call it does nothing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import Lock

import httpx


class RequestLeavesConfiguration(ValueError):
    """A request was about to use a host or a key the model is not configured with."""

    def __init__(self, message: str, *, provider_called: bool = False) -> None:
        self.provider_called = provider_called
        super().__init__(message)


def _another_host(
    configured: str, actual: str, *, redirected: bool
) -> RequestLeavesConfiguration:
    if redirected:
        return RequestLeavesConfiguration(
            f"The endpoint {configured} redirected the request to {actual}. It was "
            "not followed, so the API key stayed with the configured endpoint. If "
            f"{actual} is the right one, set it as the model's API base.",
            provider_called=True,
        )
    return RequestLeavesConfiguration(
        f"The request would go to {actual}, but the model's endpoint is "
        f"{configured}. Nothing was sent. The model name, a request parameter "
        "or an environment variable selects the other host. Change that, or "
        f"set {actual} as the model's API base if it is the right one."
    )


def _another_key(configured: str) -> RequestLeavesConfiguration:
    return RequestLeavesConfiguration(
        "This model has no API key, and the request would carry one from the "
        f"environment to {configured}. Nothing was sent, because that key may "
        "belong to another provider. Set the model's API key."
    )


def _carries_a_key(request: httpx.Request) -> bool:
    values = (request.headers.get(name, "") for name in _KEY_HEADERS)
    # LiteLLM writes the absence of a key into the header on some routes.
    return any(value.strip() not in ("", "Bearer", "Bearer None") for value in values)


def _origin(url: httpx.URL) -> str:
    port = "" if url.port is None else f":{url.port}"
    return f"{url.scheme}://{url.raw_host.decode('ascii')}{port}"


# Where the three protocols carry an API key.
_KEY_HEADERS = ("authorization", "x-api-key", "api-key")

# The one completion route of LiteLLM that sends without ``httpx``.
_UNCHECKED_ROUTE = "aiohttp_openai"


def require_a_checked_route(arguments: Mapping[str, object]) -> None:
    """Refuse the route whose requests the check cannot see."""

    if arguments.get("custom_llm_provider") == _UNCHECKED_ROUTE:
        raise ValueError(
            f"The request parameter custom_llm_provider={_UNCHECKED_ROUTE!r} selects "
            "a route that Perdura cannot keep on the model's API base. Use 'openai' "
            "instead, which sends the same request."
        )


class ConfiguredEndpoint:
    """The one endpoint a LiteLLM request may reach."""

    def __init__(self, api_base: str, *, has_key: bool) -> None:
        try:
            url = httpx.URL(api_base.strip())
        except httpx.InvalidURL:
            url = httpx.URL("")
        if url.scheme not in ("http", "https") or not url.host:
            raise ValueError(
                "The model's API base must be a URL that starts with http:// or "
                "https:// and names a host."
            )
        self._origin = _origin(url)
        # The same host over TLS, both on their default ports.
        self._upgraded = (
            _origin(url.copy_with(scheme="https"))
            if url.scheme == "http" and url.port is None
            else self._origin
        )
        self._has_key = has_key
        self._reached = False
        self._refused: RequestLeavesConfiguration | None = None

    def check(self, request: httpx.Request) -> None:
        origin = _origin(request.url)
        if origin not in (self._origin, self._upgraded):
            self._refused = _another_host(
                self._origin, origin, redirected=self._reached
            )
            raise self._refused
        if not self._has_key and _carries_a_key(request):
            self._refused = _another_key(self._origin)
            raise self._refused
        self._reached = True
        # LiteLLM goes on without a side lookup it could not make, such as a
        # tokenizer file; what this request fails of is then its own.
        self._refused = None

    @contextmanager
    def held(self) -> Iterator[None]:
        """Let the LiteLLM requests of this block reach only this endpoint."""

        # LiteLLM runs parts of a call in worker threads and tasks of its own,
        # and copies the context into them.
        token = _current.set(self)
        try:
            yield
        except Exception as error:
            # LiteLLM wraps whatever a client raises in a transport error.
            if self._refused is not None and error is not self._refused:
                raise self._refused from error
            raise
        finally:
            _current.reset(token)


_current: ContextVar[ConfiguredEndpoint | None] = ContextVar(
    "litellm_configured_endpoint", default=None
)


def _check(request: httpx.Request) -> None:
    endpoint = _current.get()
    if endpoint is not None:
        endpoint.check(request)


async def _check_async(request: httpx.Request) -> None:
    _check(request)


_install_lock = Lock()
_installed = False


def check_litellm_requests() -> None:
    """Put the check on every ``httpx`` client that sends during a LiteLLM call."""

    global _installed
    with _install_lock:
        if _installed:
            return
        _installed = True
        _hook_on_send(httpx.AsyncClient, _check_async)
        _hook_on_send(httpx.Client, _check)


def _hook_on_send(
    client_type: type[httpx.AsyncClient] | type[httpx.Client],
    hook: Callable[[httpx.Request], object],
) -> None:
    send = client_type.send

    @wraps(send)
    def checked_send(
        client: httpx.AsyncClient | httpx.Client, *args: object, **kwargs: object
    ) -> object:
        if _current.get() is not None and hook not in client.event_hooks["request"]:
            hooks = client.event_hooks
            client.event_hooks = {**hooks, "request": [*hooks["request"], hook]}
        return send(client, *args, **kwargs)

    type.__setattr__(client_type, "send", checked_send)


__all__ = [
    "ConfiguredEndpoint",
    "RequestLeavesConfiguration",
    "check_litellm_requests",
    "require_a_checked_route",
]
