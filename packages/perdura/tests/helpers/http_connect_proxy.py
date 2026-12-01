"""One local HTTP CONNECT proxy that tunnels to an origin on this machine."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


@asynccontextmanager
async def http_connect_proxy(
    origin_port: int,
) -> AsyncIterator[tuple[int, list[bytes]]]:
    """Yield the port of a CONNECT proxy and the request heads it received."""

    requests: list[bytes] = []

    async def _copy(
        source: asyncio.StreamReader,
        destination: asyncio.StreamWriter,
    ) -> None:
        while chunk := await source.read(64 * 1024):
            destination.write(chunk)
            await destination.drain()

    async def serve(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        requests.append(request)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        origin_reader, origin_writer = await asyncio.open_connection(
            "127.0.0.1", origin_port
        )
        pumps = (
            asyncio.create_task(_copy(reader, origin_writer)),
            asyncio.create_task(_copy(origin_reader, writer)),
        )
        _done, pending = await asyncio.wait(
            pumps,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        origin_writer.close()
        await origin_writer.wait_closed()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    sockets = server.sockets
    if sockets is None or len(sockets) != 1:
        server.close()
        await server.wait_closed()
        raise AssertionError(f"expected one proxy socket; got={sockets!r}")
    port = int(sockets[0].getsockname()[1])
    try:
        yield port, requests
    finally:
        server.close()
        await server.wait_closed()


__all__ = ["http_connect_proxy"]
