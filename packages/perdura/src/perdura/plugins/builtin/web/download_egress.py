"""A Host-controlled GET download preserves per-endpoint read authorization."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

from perdura.abi.execution.network import (
    NetworkByteStream,
    NetworkDatagramSocket,
    NetworkDestinationRequirement,
    NetworkEgressPort,
    NetworkHttpAccess,
    NetworkHttpExchange,
    NetworkHttpRequestHead,
    NetworkStreamPolicy,
)


class DownloadReadEgress:
    def __init__(self, port: NetworkEgressPort) -> None:
        self._port = port

    @property
    def policy(self) -> NetworkStreamPolicy:
        return self._port.policy

    @asynccontextmanager
    async def open_http(
        self, head: NetworkHttpRequestHead, body: AsyncIterator[bytes]
    ) -> AsyncIterator[NetworkHttpExchange]:
        if head.method != "GET":
            raise PermissionError("A download admits only the Host's fixed GET")
        # The Host constructs an empty GET body; do not let an adapter carry
        # agent-controlled bytes under read authority.
        async for block in body:
            if block:
                raise PermissionError("A download read cannot transmit a request body")
        # Every hop, a cross-origin redirect included, is admitted by the port
        # at READ below; the download's redirect guard has already stripped every
        # credential header from it.

        async def empty() -> AsyncIterator[bytes]:
            yield b""

        async with self._port.open_http(
            head.model_copy(update={"access": NetworkHttpAccess.READ}), empty()
        ) as exchange:
            yield exchange

    def open_tcp(
        self, destination: NetworkDestinationRequirement
    ) -> AbstractAsyncContextManager[NetworkByteStream]:
        raise PermissionError("A download read does not admit a raw stream")

    def open_udp(
        self, destination: NetworkDestinationRequirement
    ) -> AbstractAsyncContextManager[NetworkDatagramSocket]:
        raise PermissionError("A download read does not admit a datagram socket")
