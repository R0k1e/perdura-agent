"""Typed Codex App Server adapter for one package-owned connector session."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Self

from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.json import (
    JsonObject,
    is_string_object_mapping,
    validate_json_object_projection,
)
from perdura.abi.plugin.host_cli import HostCliExecutorPort, HostCliProcessPort
from pydantic import BaseModel, ConfigDict

_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_CODEX_APPS_SERVER = "codex_apps"


class CodexAppToolCallResult(BaseModel):
    """One validated connector call result normalized for the MCP driver.

    ``content`` keeps the wire content blocks, including any base64. The MCP
    driver rewrites blobs; this adapter does not build a second result shape.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: tuple[JsonObject, ...] = ()
    structured_content: JsonObject | None = None
    is_error: bool


class CodexAppServerSession:
    """One sequential JSON-RPC session owned by one Perdura MCP session."""

    def __init__(
        self,
        *,
        app_id: str,
        process: HostCliProcessPort,
        timeout_seconds: float,
    ) -> None:
        self._app_id = app_id
        self._process = process
        if process.stdin is None or process.stdout is None:
            raise RuntimeError(
                "CodexAppServerSession requires piped stdin and stdout; "
                f"executable_pid={process.pid!r}"
            )
        self._stdin = process.stdin
        self._stdout = process.stdout
        self._timeout_seconds = timeout_seconds
        self._next_request_id = 1
        self._thread_id: str | None = None
        self._tools: tuple[JsonObject, ...] = ()

    @classmethod
    @asynccontextmanager
    async def open(
        cls,
        *,
        app_id: str,
        host_cli_executor: HostCliExecutorPort,
        executable: str,
        executable_args: tuple[str, ...] = (),
        timeout_seconds: float,
    ) -> AsyncIterator[Self]:
        normalized_app_id = app_id.strip()
        if not normalized_app_id:
            raise ValueError("CodexAppServerSession.open app_id must be non-empty")
        normalized_executable = executable.strip()
        if not normalized_executable:
            raise ValueError("CodexAppServerSession.open executable must be non-empty")
        if timeout_seconds <= 0:
            raise ValueError(
                "CodexAppServerSession.open timeout_seconds must be positive; "
                f"got timeout_seconds={timeout_seconds!r}"
            )
        process = await host_cli_executor.spawn(
            (normalized_executable, *executable_args),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        session = cls(
            app_id=normalized_app_id,
            process=process,
            timeout_seconds=timeout_seconds,
        )
        try:
            yield session
        finally:
            await session.aclose()

    async def initialize(self) -> None:
        await self._request(
            "initialize",
            {
                "clientInfo": {"name": "perdura", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            },
        )
        app_response = await self._request(
            "app/read",
            {"appIds": [self._app_id], "includeTools": True},
        )
        self._require_accessible_app(app_response)
        thread_response = await self._request(
            "thread/start",
            {
                "approvalPolicy": "never",
                "ephemeral": True,
                "experimentalRawEvents": False,
                "sandbox": "read-only",
            },
        )
        self._thread_id = _required_nested_text(
            thread_response,
            outer="thread",
            inner="id",
            location="Codex App Server thread/start response",
        )
        self._tools = await self._discover_tools()
        if not self._tools:
            raise RuntimeError(
                "Codex App Server exposed no tools for connector; "
                f"app_id={self._app_id!r} server={_CODEX_APPS_SERVER!r}"
            )

    async def list_tools(self) -> list[JsonObject]:
        if self._thread_id is None:
            raise RuntimeError("CodexAppServerSession.list_tools requires initialize")
        return [dict(tool) for tool in self._tools]

    async def call_tool(
        self,
        tool_name: str,
        arguments: JsonObject,
    ) -> CodexAppToolCallResult:
        thread_id = self._thread_id
        if thread_id is None:
            raise RuntimeError("CodexAppServerSession.call_tool requires initialize")
        known_names = frozenset(str(tool["name"]) for tool in self._tools)
        if tool_name not in known_names:
            raise OperationRefused(
                "mcp: this connector has no tool of that name; list its tools first.",
                details={"app_id": self._app_id, "tool": tool_name},
            )
        response = await self._request(
            "mcpServer/tool/call",
            {
                "server": _CODEX_APPS_SERVER,
                "threadId": thread_id,
                "tool": tool_name,
                "arguments": arguments,
            },
        )
        content = response.get("content")
        if not isinstance(content, list):
            raise ValueError(
                "Codex App Server mcpServer/tool/call response requires content; "
                f"tool={tool_name!r} actual_type={type(content).__name__}"
            )
        content_blocks: list[JsonObject] = []
        for index, block in enumerate(content):
            if not is_string_object_mapping(block):
                raise ValueError(
                    "Codex App Server tool content block must be an object; "
                    f"tool={tool_name!r} index={index!r}"
                )
            content_blocks.append(
                validate_json_object_projection(
                    dict(block),
                    location="Codex App Server content block",
                )
            )
        structured_raw = response.get("structuredContent")
        structured = (
            None
            if structured_raw is None
            else validate_json_object_projection(
                structured_raw,
                location="Codex App Server structuredContent",
            )
        )
        error_raw = response.get("isError", False)
        if error_raw is not None and not isinstance(error_raw, bool):
            raise ValueError(
                "Codex App Server mcpServer/tool/call isError must be boolean; "
                f"tool={tool_name!r} actual_type={type(error_raw).__name__}"
            )
        return CodexAppToolCallResult(
            content=tuple(content_blocks),
            structured_content=structured,
            is_error=error_raw is True,
        )

    async def aclose(self) -> None:
        await asyncio.shield(self._process.terminate(grace_s=2.0))

    async def _discover_tools(self) -> tuple[JsonObject, ...]:
        thread_id = self._thread_id
        if thread_id is None:
            raise RuntimeError("CodexAppServerSession._discover_tools requires thread")
        cursor: str | None = None
        discovered: list[JsonObject] = []
        while True:
            params: JsonObject = {"threadId": thread_id}
            if cursor is not None:
                params["cursor"] = cursor
            response = await self._request("mcpServerStatus/list", params)
            data = response.get("data")
            if not isinstance(data, list):
                raise ValueError(
                    "Codex App Server mcpServerStatus/list requires data array; "
                    f"actual_type={type(data).__name__}"
                )
            discovered.extend(self._tools_from_status_page(data))
            next_cursor = response.get("nextCursor")
            if next_cursor is None:
                break
            if not isinstance(next_cursor, str) or not next_cursor:
                raise ValueError(
                    "Codex App Server nextCursor must be non-empty text or null; "
                    f"actual={next_cursor!r}"
                )
            cursor = next_cursor
        names = tuple(str(tool["name"]) for tool in discovered)
        if len(names) != len(frozenset(names)):
            raise ValueError(
                "Codex App Server returned duplicate connector tool names; "
                f"app_id={self._app_id!r} names={names!r}"
            )
        return tuple(discovered)

    def _tools_from_status_page(self, statuses: Sequence[object]) -> list[JsonObject]:
        discovered: list[JsonObject] = []
        for status in statuses:
            if not is_string_object_mapping(status):
                raise ValueError(
                    "Codex App Server status entry must be an object; "
                    f"actual_type={type(status).__name__}"
                )
            if status.get("name") != _CODEX_APPS_SERVER:
                continue
            tools = status.get("tools")
            if not isinstance(tools, Mapping):
                raise ValueError("Codex App Server codex_apps status requires tools")
            for raw_tool in tools.values():
                if not is_string_object_mapping(raw_tool):
                    raise ValueError(
                        "Codex App Server tool descriptor must be an object; "
                        f"actual_type={type(raw_tool).__name__}"
                    )
                metadata = raw_tool.get("_meta")
                if not is_string_object_mapping(metadata):
                    continue
                if metadata.get("connector_id") != self._app_id:
                    continue
                tool = validate_json_object_projection(
                    raw_tool,
                    location="Codex App Server tool descriptor",
                )
                name = tool.get("name")
                input_schema = tool.get("inputSchema")
                if not isinstance(name, str) or not name:
                    raise ValueError(
                        "Codex App Server connector tool requires a non-empty name; "
                        f"app_id={self._app_id!r}"
                    )
                if not isinstance(input_schema, dict):
                    raise ValueError(
                        "Codex App Server connector tool requires inputSchema; "
                        f"app_id={self._app_id!r} tool={name!r}"
                    )
                discovered.append(tool)
        return discovered

    def _require_accessible_app(self, response: JsonObject) -> None:
        missing = response.get("missingAppIds")
        if not isinstance(missing, list):
            raise ValueError(
                "Codex App Server app/read requires missingAppIds array; "
                f"app_id={self._app_id!r}"
            )
        if self._app_id in missing:
            raise RuntimeError(
                "Codex App Server cannot resolve package AppID; "
                f"app_id={self._app_id!r}"
            )
        apps = response.get("apps")
        if not isinstance(apps, list):
            raise ValueError(
                "Codex App Server app/read requires apps array; "
                f"app_id={self._app_id!r}"
            )
        matches = tuple(
            app
            for app in apps
            if is_string_object_mapping(app) and app.get("id") == self._app_id
        )
        if len(matches) != 1:
            raise RuntimeError(
                "Codex App Server app/read requires exactly one AppID match; "
                f"app_id={self._app_id!r} matches={len(matches)}"
            )
        accessible = matches[0].get("isAccessible", True)
        if accessible is not True:
            raise RuntimeError(
                "Codex App Server AppID is not accessible to the Host user; "
                f"app_id={self._app_id!r}"
            )

    async def _request(self, method: str, params: JsonObject) -> JsonObject:
        request_id = self._next_request_id
        self._next_request_id += 1
        request = {"id": request_id, "method": method, "params": params}
        encoded = json.dumps(request, separators=(",", ":")).encode("utf-8") + b"\n"
        return await asyncio.wait_for(
            self._request_until_response(
                method=method,
                request_id=request_id,
                encoded=encoded,
            ),
            timeout=self._timeout_seconds,
        )

    async def _request_until_response(
        self,
        *,
        method: str,
        request_id: int,
        encoded: bytes,
    ) -> JsonObject:
        self._stdin.write(encoded)
        await self._stdin.drain()
        while True:
            response = await self._receive_object(method=method)
            if "method" in response:
                await self._reject_server_request(response)
                continue
            if response.get("id") != request_id:
                raise ValueError(
                    "Codex App Server response request id mismatch; "
                    f"method={method!r} expected={request_id!r} "
                    f"actual={response.get('id')!r}"
                )
            error = response.get("error")
            if error is not None:
                raise RuntimeError(
                    "Codex App Server request failed; "
                    f"method={method!r} error={_redacted_error(error)!r}"
                )
            result = response.get("result")
            return validate_json_object_projection(
                result,
                location=f"Codex App Server {method} result",
            )

    async def _receive_object(self, *, method: str) -> JsonObject:
        line = await self._stdout.readline()
        if not line.endswith(b"\n") or len(line) > _MAX_RESPONSE_BYTES:
            raise ValueError(
                "Codex App Server response exceeded the bounded JSON line; "
                f"method={method!r} bytes={len(line)}"
            )
        try:
            decoded = line.decode("utf-8")
            raw: object = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(
                "Codex App Server response must be one UTF-8 JSON object line; "
                f"method={method!r} reason={error}"
            ) from error
        return validate_json_object_projection(
            raw,
            location=f"Codex App Server {method} response",
        )

    async def _reject_server_request(self, request: JsonObject) -> None:
        request_id = request.get("id")
        if request_id is None:
            return
        response = {
            "id": request_id,
            "error": {
                "code": -32601,
                "message": "Perdura does not support Codex App Server elicitation",
            },
        }
        encoded = json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
        self._stdin.write(encoded)
        await self._stdin.drain()


def _required_nested_text(
    value: JsonObject,
    *,
    outer: str,
    inner: str,
    location: str,
) -> str:
    nested = value.get(outer)
    if not is_string_object_mapping(nested):
        raise ValueError(
            f"{location} requires object field {outer!r}; "
            f"actual_type={type(nested).__name__}"
        )
    text = nested.get(inner)
    if not isinstance(text, str) or not text.strip():
        raise ValueError(
            f"{location} requires non-empty {outer}.{inner}; actual={text!r}"
        )
    return text.strip()


def _redacted_error(value: object) -> str:
    if is_string_object_mapping(value):
        code = value.get("code")
        message = value.get("message")
        return f"code={code!r} message_type={type(message).__name__}"
    return f"type={type(value).__name__}"


def default_codex_executable_args() -> tuple[str, ...]:
    """Return the immutable App Server launch arguments."""

    return ("app-server", "--listen", "stdio://")


__all__ = [
    "CodexAppServerSession",
    "CodexAppToolCallResult",
    "default_codex_executable_args",
]
