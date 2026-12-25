"""Single session factory for native MCP and Codex App connectors.

This is the MCP plugin's implementation module: it loads the MCP SDK, and the
driver reaches it only through `EXTERNAL_TOOL_SESSIONS`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager

from mcp import ClientSession
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.host_cli import HostCliExecutorPort
from perdura.abi.plugin.mcp_runtime import (
    CodexAppRuntimeServerConfig,
    ExternalToolRuntimeConfig,
    MCPRuntimeServerConfig,
)
from perdura.plugins.builtin.mcp.codex_app_server import (
    CodexAppServerSession,
    default_codex_executable_args,
)
from perdura.plugins.builtin.mcp.session_credentials import SessionCredentials
from perdura.plugins.builtin.mcp.sessions import (
    ExternalToolCallResult,
    ExternalToolSession,
)
from perdura.plugins.builtin.mcp.transports import open_mcp_transport


class McpSdkSession:
    """Normalize the MCP SDK session into the single worker protocol."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def initialize(self) -> None:
        await self._session.initialize()

    async def list_tools(self) -> list[JsonObject]:
        result = await self._session.list_tools()
        return [
            validate_json_object_projection(
                tool.model_dump(),
                location="MCP SDK tool descriptor",
            )
            for tool in result.tools
        ]

    async def call_tool(
        self,
        tool_name: str,
        arguments: JsonObject,
    ) -> ExternalToolCallResult:
        result = await self._session.call_tool(tool_name, dict(arguments))
        content = tuple(
            validate_json_object_projection(
                item.model_dump(mode="json", by_alias=True, exclude_none=True),
                location="MCP SDK content block",
            )
            for item in result.content
        )
        structured = (
            None
            if result.structuredContent is None
            else validate_json_object_projection(
                result.structuredContent,
                location="MCP SDK structuredContent",
            )
        )
        return ExternalToolCallResult(
            content=content,
            structured_content=structured,
            is_error=result.isError,
        )


class CodexExternalToolSession:
    """Normalize a Codex App session into the single worker protocol."""

    def __init__(self, session: CodexAppServerSession) -> None:
        self._session = session

    async def initialize(self) -> None:
        await self._session.initialize()

    async def list_tools(self) -> list[JsonObject]:
        return await self._session.list_tools()

    async def call_tool(
        self,
        tool_name: str,
        arguments: JsonObject,
    ) -> ExternalToolCallResult:
        result = await self._session.call_tool(tool_name, arguments)
        return ExternalToolCallResult(
            content=result.content,
            structured_content=result.structured_content,
            is_error=result.is_error,
        )


@asynccontextmanager
async def open_external_tool_session(
    config: ExternalToolRuntimeConfig,
    *,
    host_cli_executor: HostCliExecutorPort | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
    credentials: SessionCredentials | None = None,
) -> AsyncIterator[ExternalToolSession]:
    """Open exactly one concrete session behind the shared MCP worker seam.

    `authorize` guards the network traffic of a remote transport, and
    `credentials` renews the token it sends.
    """

    stack = AsyncExitStack()
    try:
        if isinstance(config, MCPRuntimeServerConfig):
            streams = await stack.enter_async_context(
                open_mcp_transport(
                    config,
                    host_cli_executor=host_cli_executor,
                    authorize=authorize,
                    credentials=credentials,
                )
            )
            session = await stack.enter_async_context(
                ClientSession(streams.read_stream, streams.write_stream)
            )
            yield McpSdkSession(session)
            return
        if not isinstance(config, CodexAppRuntimeServerConfig):
            raise TypeError(
                "open_external_tool_session received unsupported config; "
                f"actual_type={type(config).__name__}"
            )
        if host_cli_executor is None:
            raise RuntimeError(
                "Codex App connector requires the unified Host CLI executor"
            )
        codex_session = await stack.enter_async_context(
            CodexAppServerSession.open(
                app_id=config.app_id,
                host_cli_executor=host_cli_executor,
                executable="codex",
                executable_args=default_codex_executable_args(),
                timeout_seconds=config.connect_timeout_ms / 1000,
            )
        )
        yield CodexExternalToolSession(codex_session)
    finally:
        await stack.aclose()


__all__ = ["open_external_tool_session"]
