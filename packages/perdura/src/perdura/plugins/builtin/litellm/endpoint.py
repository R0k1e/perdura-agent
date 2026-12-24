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
from typing import Concatenate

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
        "This model has no API key, and the request would carry one to "
        f"{configured} that belongs elsewhere. Nothing was sent. Set the model's "
        "API key."
    )


def _keys(request: httpx.Request) -> tuple[str, ...]:
    values = (request.headers.get(name, "").strip() for name in _KEY_HEADERS)
    # LiteLLM writes the absence of a key into the header on some routes.
    return tuple(value for value in values if value not in _NO_KEY_HEADERS)


def _leave_out(keys: tuple[str, ...], request: httpx.Request) -> None:
    for name in _KEY_HEADERS:
        if any(key in request.headers.get(name, "") for key in keys):
            del request.headers[name]


def _origin(url: httpx.URL) -> str:
    port = "" if url.port is None else f":{url.port}"
    return f"{url.scheme}://{url.raw_host.decode('ascii')}{port}"


def _origin_of(api_base: str) -> str | None:
    """The scheme, host and port of a base, or None when it names no web host."""

    try:
        url = httpx.URL(api_base.strip())
    except httpx.InvalidURL:
        return None
    return _origin(url) if url.scheme in ("http", "https") and url.host else None


# Given to LiteLLM as the key when none may be sent. Without any key it takes
# one from the environment or refuses to send; the check removes this one.
NO_API_KEY = "perdura-no-api-key"  # pragma: allowlist secret


# Where the three protocols carry an API key.
_KEY_HEADERS = ("authorization", "x-api-key", "api-key")
_NO_KEY_HEADERS = ("", "Bearer", "Bearer None")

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

    def __init__(
        self,
        api_base: str,
        *,
        keys: tuple[str, ...] | None,
        withheld: tuple[str, ...] = (),
        sign_in: tuple[str, ...] = (),
    ) -> None:
        """Hold requests to this base.

        ``keys`` are the only ones a request may carry; ``None`` permits what
        LiteLLM chose. Those ``withheld`` are left out of it. ``sign_in`` names
        where LiteLLM may exchange an identity for a token first.
        """

        origin = _origin_of(api_base)
        if origin is None:
            raise ValueError(
                "The model's API base must be a URL that starts with http:// or "
                "https:// and names a host."
            )
        url = httpx.URL(origin)
        self._origin = origin
        # The same host over TLS, both on their default ports.
        self._upgraded = (
            _origin(url.copy_with(scheme="https"))
            if url.scheme == "http" and url.port is None
            else self._origin
        )
        self._keys = keys
        self._withheld = (NO_API_KEY, *withheld)
        self._sign_in = sign_in
        self._reached = False
        self._refused: RequestLeavesConfiguration | None = None

    def check(self, request: httpx.Request) -> None:
        origin = _origin(request.url)
        if origin in self._sign_in and not self._reached:
            return
        if origin not in (self._origin, self._upgraded):
            self._refused = _another_host(
                self._origin, origin, redirected=self._reached
            )
            raise self._refused
        _leave_out(self._withheld, request)
        if not all(map(self._may_carry, _keys(request))):
            self._refused = _another_key(self._origin)
            raise self._refused
        self._reached = True
        # LiteLLM goes on without a side lookup it could not make, such as a
        # tokenizer file; what this request fails of is then its own.
        self._refused = None

    def _may_carry(self, carried: str) -> bool:
        return self._keys is None or any(key in carried for key in self._keys)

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
        type.__setattr__(
            httpx.AsyncClient, "send", _hooked(httpx.AsyncClient.send, _check_async)
        )
        type.__setattr__(httpx.Client, "send", _hooked(httpx.Client.send, _check))


def _hooked[C: httpx.AsyncClient | httpx.Client, **P, R](
    send: Callable[Concatenate[C, P], R], hook: Callable[[httpx.Request], object]
) -> Callable[Concatenate[C, P], R]:
    @wraps(send)
    def checked_send(client: C, /, *args: P.args, **kwargs: P.kwargs) -> R:
        if _current.get() is not None and hook not in client.event_hooks["request"]:
            hooks = client.event_hooks
            client.event_hooks = {**hooks, "request": [*hooks["request"], hook]}
        return send(client, *args, **kwargs)

    return checked_send


def takes_its_providers_own_key(api_base: str, own_api_bases: tuple[str, ...]) -> bool:
    """Whether a base is the provider's own API or the one its variable states."""

    origin = _origin_of(api_base)
    return origin is not None and origin in map(_origin_of, own_api_bases)


__all__ = [
    "NO_API_KEY",
    "ConfiguredEndpoint",
    "RequestLeavesConfiguration",
    "check_litellm_requests",
    "require_a_checked_route",
    "takes_its_providers_own_key",
]
