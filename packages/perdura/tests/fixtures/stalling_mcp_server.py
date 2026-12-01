"""MCP server with one tool whose call waits indefinitely.

Exposes two tools:
  stall() -> None — waits until the caller cancels.
  echo(message: str) -> str — returns the message at once.

The server handles requests concurrently, so ``echo`` answers while a ``stall``
is still pending: a client that does not get its ``echo`` back is waiting on
itself, not on this server.

Run as: python stalling_mcp_server.py
Communicates over stdio using the MCP protocol.
"""

import asyncio

from mcp.server.fastmcp import FastMCP

_mcp = FastMCP("stalling-test")


@_mcp.tool()
async def stall() -> None:
    """Wait for cancellation."""
    await asyncio.Event().wait()


@_mcp.tool()
def echo(message: str) -> str:
    """Return the input message unchanged."""
    return message


if __name__ == "__main__":
    _mcp.run(transport="stdio")
