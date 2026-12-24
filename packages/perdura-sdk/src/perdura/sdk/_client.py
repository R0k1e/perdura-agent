"""Public client capabilities over the sole generated native transport."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from perdura.sdk._generated.client_types import (
    ClientCallOptions,
    IdempotencyKey,
)
from perdura.sdk._generated.transport import GeneratedPublicTransport
from perdura.sdk._options import keyed_options
from perdura.sdk.channels import ChannelAPI
from perdura.sdk.contexts import ContextAPI
from perdura.sdk.errors import RemoteFailure
from perdura.sdk.events import EventAPI
from perdura.sdk.files import FileAPI
from perdura.sdk.interactions import InteractionAPI
from perdura.sdk.workspaces import WorkspaceAPI
from returns.result import Result


class _ReplaceClosedIdleTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._inner.handle_async_request(request)
        except (httpx.NetworkError, httpx.RemoteProtocolError) as error:
            if isinstance(error, httpx.ConnectError):
                raise
            return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


class Client:
    """Remote Python client for native Public HTTP capabilities."""

    _backend: GeneratedPublicTransport
    _options: ClientCallOptions | None
    channels: ChannelAPI
    contexts: ContextAPI
    events: EventAPI
    interactions: InteractionAPI
    files: FileAPI
    workspaces: WorkspaceAPI

    def __init__(self) -> None:
        raise TypeError(
            "[Client.__init__] direct construction is forbidden; "
            "use Client.connect(...)"
        )

    @classmethod
    def _from_backend(
        cls,
        backend: GeneratedPublicTransport,
        call_options: ClientCallOptions | None = None,
    ) -> Client:
        client = cls.__new__(cls)
        client._backend = backend
        client._options = call_options
        client.channels = ChannelAPI(backend, call_options)
        client.contexts = ContextAPI(backend, call_options)
        client.events = EventAPI(backend, call_options)
        client.interactions = InteractionAPI(backend, call_options)
        client.files = FileAPI(backend, call_options)
        client.workspaces = WorkspaceAPI(backend, call_options)
        return client

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        base_url: str,
        *,
        token: str | None = None,
        timeout: httpx.Timeout | float = 3600.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> AsyncIterator[Client]:
        """Send an explicit Instance token on every request, including streams.

        Omission sends no credential and lets the Host return its typed
        authentication refusal. The SDK never reads local credential material.
        """
        backend = GeneratedPublicTransport(
            base_url,
            token=token,
            timeout=timeout,
            transport=_ReplaceClosedIdleTransport() if transport is None else transport,
        )
        client = cls._from_backend(backend)
        try:
            yield client
        finally:
            await backend.aclose()

    def with_call_options(self, call_options: ClientCallOptions) -> Client:
        return Client._from_backend(self._backend, call_options)

    async def rotate_api_token(
        self, *, idempotency_key: IdempotencyKey
    ) -> Result[None, RemoteFailure]:
        """Rotate on the running Host; acquire its replacement file out of band."""
        return await self._backend.rotate_api_token(
            call_options=keyed_options(self._options, idempotency_key)
        )
