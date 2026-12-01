"""Opaque MCP runtime identities and the module its Tool surface lives under."""

from typing import Annotated, NewType

from perdura.abi.plugin.runtime_settings import (
    McpConnectId,
    qualified_mcp_connect_id,
)
from pydantic import Field

MCPSessionId = NewType("MCPSessionId", Annotated[str, Field(min_length=1)])

MCP_TOOL_MODULE = "mcp"
"""The public module used for registered callable names and attribution.

Access requirements name the actual MCP server and selected credential objects.
"""

MCP_HANDLE_TYPE = "MCPHandle"
"""The Handle type of one MCP server session, named by the driver and the Handle."""

__all__ = [
    "MCP_HANDLE_TYPE",
    "MCP_TOOL_MODULE",
    "MCPSessionId",
    "McpConnectId",
    "qualified_mcp_connect_id",
]
