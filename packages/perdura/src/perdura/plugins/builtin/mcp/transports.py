"""MCP client transport adapters for stdio, Streamable HTTP, and SSE."""

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import httpx
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage
from perdura.abi.plugin.host_cli import (
    HostCliExecutorPort,
    HostCliStdinPort,
    HostCliStdoutPort,
)
from perdura.abi.plugin.mcp_oauth import (
    McpOAuthAuthorizationRequired,
    McpOAuthRenewalUnavailable,
    McpOAuthTransportAuthorization,
)
from perdura.abi.plugin.mcp_runtime import MCPRuntimeServerConfig
from perdura.abi.plugin.runtime_settings import McpTransport
from perdura.plugins.builtin.mcp.session_credentials import SessionCredentials
from pydantic import ValidationError

_SESSION_TERMINATION_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class McpTransportStreams:
    read_stream: MemoryObjectReceiveStream[SessionMessage | Exception]
    write_stream: MemoryObjectSendStream[SessionMessage]


async def _read_stdio_messages(
    stdout: HostCliStdoutPort,
    messages: MemoryObjectSendStream[SessionMessage | Exception],
) -> None:
    buffer = bytearray()
    searched = 0
    async with messages:
        while chunk := await stdout.read(65_536):
            buffer.extend(chunk)
            while (newline := buffer.find(b"\n", searched)) >= 0:
                line = bytes(buffer[:newline])
                del buffer[: newline + 1]
                searched = 0
                try:
                    message = JSONRPCMessage.model_validate_json(line)
                except ValidationError as error:
                    await messages.send(error)
                else:
                    await messages.send(SessionMessage(message))
            searched = len(buffer)


async def _write_stdio_messages(
    stdin: HostCliStdinPort,
    messages: MemoryObjectReceiveStream[SessionMessage],
) -> None:
    async with messages:
        async for session_message in messages:
            encoded = session_message.message.model_dump_json(
                by_alias=True,
                exclude_none=True,
            )
            stdin.write((encoded + "\n").encode("utf-8"))
            await stdin.drain()


@asynccontextmanager
async def _open_stdio_transport(
    config: MCPRuntimeServerConfig,
    executor: HostCliExecutorPort,
) -> AsyncIterator[McpTransportStreams]:
    configured_command = config.command
    if configured_command is None:
        raise ValueError(
            f"open_mcp_transport: stdio config has no command; server={config.name!r}"
        )
    executor.require_non_root_principal()
    command_path = Path(configured_command)
    command = (
        str((Path(config.cwd or Path.cwd()) / command_path).absolute())
        if not command_path.is_absolute() and command_path.name != configured_command
        else configured_command
    )
    process = await executor.spawn(
        (command, *config.args),
        cwd=config.cwd,
        invocation=config.env,
    )
    try:
        stdin, stdout = process.stdin, process.stdout
        if stdin is None or stdout is None:
            raise RuntimeError(
                "MCP stdio transport requires piped stdin and stdout; "
                f"server={config.name!r} pid={process.pid!r}"
            )
        read_writer, read_stream = anyio.create_memory_object_stream[
            SessionMessage | Exception
        ](0)
        write_stream, write_reader = anyio.create_memory_object_stream[SessionMessage](
            0
        )
        async with (
            read_stream,
            write_stream,
            read_writer,
            write_reader,
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(_read_stdio_messages, stdout, read_writer)
            tasks.start_soon(_write_stdio_messages, stdin, write_reader)
            try:
                yield McpTransportStreams(read_stream, write_stream)
            finally:
                tasks.cancel_scope.cancel()
    finally:
        with anyio.CancelScope(shield=True):
            await process.terminate(grace_s=2.0)


def _raise_for_http_statuses(connect_id: str, failure: BaseException) -> None:
    """State an HTTP 401 anywhere in a transport's failure as its one meaning."""

    if isinstance(failure, BaseExceptionGroup):
        for member in failure.exceptions:
            _raise_for_http_statuses(connect_id, member)
    elif isinstance(failure, McpOAuthRenewalUnavailable):
        raise failure
    elif isinstance(failure, httpx.HTTPStatusError):
        McpOAuthTransportAuthorization.raise_for_status(
            connect_id=connect_id,
            status_code=failure.response.status_code,
        )


@asynccontextmanager
async def _http_status_normalized(connect_id: str) -> AsyncIterator[None]:
    try:
        yield
    except BaseExceptionGroup as failure:
        _raise_for_http_statuses(connect_id, failure)
        raise
    except httpx.HTTPStatusError as failure:
        _raise_for_http_statuses(connect_id, failure)
        raise


def _request_guard(
    authorize: Callable[[], Awaitable[None]] | None,
    *,
    termination_timeout: httpx.Timeout | None = None,
) -> dict[str, list[Callable[[httpx.Request], Awaitable[None]]]]:
    """Event hooks that re-prove authority before every HTTP request leaves.

    The SDK reconnects its streams, resumes them and answers server-initiated
    messages on its own, so those requests are not Agent calls. A refusal from
    `authorize` fails the request before any byte is sent.
    """

    if authorize is None and termination_timeout is None:
        return {}

    async def before_request(request: httpx.Request) -> None:
        # Ending the server session on close is cleanup, never new traffic.
        if request.method == "DELETE":
            if termination_timeout is not None:
                request.extensions["timeout"] = termination_timeout.as_dict()
        elif authorize is not None:
            await authorize()

    return {"request": [before_request]}


class _RenewedAuthorization(httpx.Auth):
    """Sends the session's current token, and once more after a 401.

    A server that answers 401 has not acted on the request, so sending it again
    repeats nothing. The client's request hooks run for the second one too.
    """

    def __init__(self, connect_id: str, credentials: SessionCredentials) -> None:
        self._connect_id = connect_id
        self._credentials = credentials

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        closing = request.method == "DELETE"
        if not closing:
            await self._credentials.renew(refused=False)
        sent = self._credentials.token
        request.headers["Authorization"] = f"Bearer {sent}"
        response = yield request
        if response.status_code != httpx.codes.UNAUTHORIZED or closing:
            return
        if self._credentials.token == sent:
            try:
                await self._credentials.renew(refused=True)
            except McpOAuthRenewalUnavailable as unavailable:
                self._credentials.end(unavailable)
                raise
        if self._credentials.token != sent:
            request.headers["Authorization"] = f"Bearer {self._credentials.token}"
            response = yield request
            if response.status_code != httpx.codes.UNAUTHORIZED:
                return
        self._credentials.end(McpOAuthAuthorizationRequired(self._connect_id))


@asynccontextmanager
async def open_mcp_transport(
    config: MCPRuntimeServerConfig,
    *,
    host_cli_executor: HostCliExecutorPort | None = None,
    authorize: Callable[[], Awaitable[None]] | None = None,
    credentials: SessionCredentials | None = None,
) -> AsyncIterator[McpTransportStreams]:
    """Open one MCP transport using the effective immutable launch config.

    `authorize` proves the owning Context's current permission for a remote
    endpoint before each request the transport makes, whoever initiated it.
    """

    timeout_seconds = config.connect_timeout_ms / 1000
    if config.transport is McpTransport.STDIO:
        if host_cli_executor is None:
            raise RuntimeError("MCP stdio requires the unified Host CLI executor")
        async with _open_stdio_transport(config, host_cli_executor) as streams:
            yield streams
        return

    if config.url is None:
        raise ValueError(
            "open_mcp_transport: HTTP config has no URL; "
            f"server={config.name!r} transport={config.transport.value!r}"
        )
    renewed = (
        None
        if credentials is None or credentials.token is None
        else _RenewedAuthorization(config.name, credentials)
    )
    if config.transport is McpTransport.STREAMABLE_HTTP:
        timeout = httpx.Timeout(timeout_seconds)
        # The SDK waits for DELETE before cancelling the session's streams.
        termination_timeout = httpx.Timeout(
            min(timeout_seconds, _SESSION_TERMINATION_TIMEOUT_SECONDS)
        )
        async with (
            _http_status_normalized(config.name),
            httpx.AsyncClient(
                headers=dict(config.headers),
                auth=renewed,
                timeout=timeout,
                event_hooks=_request_guard(
                    authorize, termination_timeout=termination_timeout
                ),
            ) as client,
            streamable_http_client(
                config.url,
                http_client=client,
                terminate_on_close=True,
            ) as (read_stream, write_stream, _session_id),
        ):
            yield McpTransportStreams(read_stream, write_stream)
        return

    if config.transport is McpTransport.SSE:
        hooks = _request_guard(authorize)

        def guarded_client(
            headers: dict[str, str] | None = None,
            timeout: httpx.Timeout | None = None,
            auth: httpx.Auth | None = None,
        ) -> httpx.AsyncClient:
            client = create_mcp_http_client(headers, timeout, auth)
            client.event_hooks = {**client.event_hooks, **hooks}
            return client

        async with (
            _http_status_normalized(config.name),
            sse_client(
                config.url,
                headers=dict(config.headers),
                auth=renewed,
                timeout=timeout_seconds,
                sse_read_timeout=timeout_seconds,
                httpx_client_factory=guarded_client,
            ) as (read_stream, write_stream),
        ):
            yield McpTransportStreams(read_stream, write_stream)
        return

    raise ValueError(
        "open_mcp_transport: unsupported transport; "
        f"server={config.name!r} transport={config.transport!r}"
    )


__all__ = ["McpTransportStreams", "open_mcp_transport"]
