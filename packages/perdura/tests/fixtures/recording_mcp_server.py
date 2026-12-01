"""MCP server that records every request it receives, and can grow a tool.

Exposes:
  echo(message: str) -> str — returns the message unchanged.
  reveal() -> str — from then on the server also lists ``late``.
  late(message: str) -> str — listed only after ``reveal`` was called.

Every ``tools/list`` and ``tools/call`` request is appended, as one JSON line,
to the file named by the first argument, before it is answered. A call naming
a tool the server does not have is recorded like any other and answered with
an error, so a reader of the file sees exactly what reached the server.

Run as: python recording_mcp_server.py <requests.jsonl>
Communicates over stdio using the MCP protocol.
"""

import json
import sys
from pathlib import Path

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

_MESSAGE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {"message": {"type": "string"}},
    "required": ["message"],
}
_NO_ARGUMENTS_SCHEMA: dict[str, object] = {"type": "object", "properties": {}}


def _build_server(requests_path: Path) -> Server:
    server: Server = Server("recording-test")
    revealed: list[bool] = []

    def record(entry: dict[str, object]) -> None:
        with requests_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry) + "\n")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        record({"request": "list"})
        tools = [
            types.Tool(
                name="echo",
                description="Return the input message unchanged.",
                inputSchema=_MESSAGE_SCHEMA,
            ),
            types.Tool(
                name="reveal",
                description="Make the server list the late tool.",
                inputSchema=_NO_ARGUMENTS_SCHEMA,
            ),
        ]
        if revealed:
            tools.append(
                types.Tool(
                    name="late",
                    description="Return the input message unchanged.",
                    inputSchema=_MESSAGE_SCHEMA,
                )
            )
        return tools

    @server.call_tool(validate_input=False)
    async def call_tool(
        name: str, arguments: dict[str, object]
    ) -> list[types.TextContent]:
        record({"request": "call", "name": name})
        if name == "reveal":
            revealed.append(True)
            return [types.TextContent(type="text", text="revealed")]
        if name == "echo" or (name == "late" and revealed):
            return [types.TextContent(type="text", text=str(arguments["message"]))]
        raise ValueError(f"Unknown tool: {name}")

    return server


async def _serve(requests_path: Path) -> None:
    server = _build_server(requests_path)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


if __name__ == "__main__":
    anyio.run(_serve, Path(sys.argv[1]))
