"""The session seam native MCP and Codex App connectors share.

The session opener itself is this plugin's implementation: the driver names
it by reference and the Host resolves it when a server is first connected, so
registering the plugin does not load the MCP SDK.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol, runtime_checkable

from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_cli import HostCliExecutorPort
from perdura.abi.plugin.implementation import PluginImplementationReference
from perdura.abi.plugin.manifest import plugin_name
from perdura.abi.plugin.mcp_runtime import ExternalToolRuntimeConfig
from perdura.plugins.builtin.mcp.session_credentials import SessionCredentials
from pydantic import BaseModel, ConfigDict


class ExternalToolCallResult(BaseModel):
    """Provider-neutral tool result consumed by the existing MCP worker.

    ``content`` is the server's content blocks, still carrying any base64.
    The driver, not this session, rewrites blobs into resource links.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: tuple[JsonObject, ...] = ()
    structured_content: JsonObject | None = None
    is_error: bool


class ExternalToolSession(Protocol):
    async def initialize(self) -> None: ...

    async def list_tools(self) -> list[JsonObject]: ...

    async def call_tool(
        self,
        tool_name: str,
        arguments: JsonObject,
    ) -> ExternalToolCallResult: ...


@runtime_checkable
class ExternalToolSessionOpener(Protocol):
    def open_external_tool_session(
        self,
        config: ExternalToolRuntimeConfig,
        *,
        host_cli_executor: HostCliExecutorPort | None = None,
        authorize: Callable[[], Awaitable[None]] | None = None,
        credentials: SessionCredentials | None = None,
    ) -> AbstractAsyncContextManager[ExternalToolSession]: ...


EXTERNAL_TOOL_SESSIONS = PluginImplementationReference(
    plugin=plugin_name("tool-mcp"),
    module="perdura.plugins.builtin.mcp.session_opener",
    interface=ExternalToolSessionOpener,
)


__all__ = [
    "EXTERNAL_TOOL_SESSIONS",
    "ExternalToolCallResult",
    "ExternalToolSession",
    "ExternalToolSessionOpener",
]
