"""MCPHandle and MCPTool — agent-facing wrapper for the MCP VFS driver.

Usage::

    brave_mcp = await mcp.connect('brave')
    brave_search_call = await brave_mcp.call('brave_web_search', query='perdura asyncio')
    brave_search_blocks = await brave_search_call.get()
    await brave_mcp.close()

    async with await mcp.connect('github') as github_mcp:
        github_issue_call = await github_mcp.call('create_issue', title='Bug', body='Issue body')
        github_issue_blocks = await github_issue_call.get()

Handle contract: MCPHandle represents an open stateful session with named
operations exposed as HandleTool inner classes. The MCP runtime owns the live
session and resolves committed configuration by ``server_name`` when a stable
``session_id`` must reconnect.
"""

from __future__ import annotations

import builtins
import difflib
from typing import Any, ClassVar

from perdura.abi.execution.context_operations import ContextRegisterMcpServerRequest
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.mcp_tool_row import mcp_call_arguments
from perdura.abi.plugin.runtime_settings import McpServerRegistration, McpUrlUserinfo
from perdura.abi.plugin.security import OpaqueSecretRef, SensitiveText
from perdura.abi.tool.async_result import read_async_result
from perdura.abi.tool.availability import OWN_SPACE
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.handle import (
    BaseHandle,
    HandleTool,
    ResultCapability,
    SessionHandle,
)
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CallableExecutionKind,
    CallableExecutionSpec,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    SessionProtocol,
    ToolEffect,
    ToolGist,
    ToolTier,
    handle_method_contract,
)
from perdura.plugins.builtin.mcp.config_models import MCPServerDescriptor
from perdura.plugins.builtin.mcp.driver import (
    MCP_CALL_RESULT_BLOCKS,
    MCP_CALL_TIMEOUT_SECONDS,
    _project_listed_tool,
)
from perdura.plugins.builtin.mcp.identities import (
    MCP_HANDLE_TYPE,
    MCP_TOOL_MODULE,
    MCPSessionId,
)
from perdura.primitive.secret_input import SecretInput
from perdura.primitive.text import clip_list
from pydantic import Field, TypeAdapter


def _require_mcp_handle(handle: BaseHandle) -> MCPHandle:
    if not isinstance(handle, MCPHandle):
        raise RuntimeError("mcp handle tool bound to non-MCPHandle")
    return handle


def _type_name(value: object) -> str:
    return type(value).__name__


def _normalize_tool_info(raw: dict[str, Any]) -> dict[str, Any]:
    projected = _project_listed_tool(raw)
    return {str(key): value for key, value in projected.items()}


def _split_python_string(text: str) -> tuple[str, str]:
    if not text or text[0] not in {"'", '"'}:
        return "", text
    quote = text[0]
    chars: list[str] = []
    index = 1
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            escaped = text[index + 1]
            chars.append(
                {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", "'": "'", '"': '"'}.get(
                    escaped, escaped
                )
            )
            index += 2
            continue
        if char == quote:
            return "".join(chars), text[index + 1 :]
        chars.append(char)
        index += 1
    return "".join(chars), ""


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in text:
        if char in "([{":
            depth += 1
        elif char in ")]}" and depth:
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    if tail:
        parts.append(tail)
    return parts


def _parameter_binding_name(param: str) -> tuple[str, bool]:
    """One rendered parameter's name, and whether call() must bind it.

    ``name?: type`` and ``name: type = default`` are optional; only a bare
    ``name: type`` is required.
    """
    depth = 0
    for index, char in enumerate(param):
        if char in "([{":
            depth += 1
        elif char in ")]}" and depth:
            depth -= 1
        elif depth == 0 and char in "?:":
            name = param[:index].strip()
            if char == "?":
                return name, False
            return name, not _has_top_level_default(param[index + 1 :])
    return "", False


def _has_top_level_default(type_text: str) -> bool:
    depth = 0
    quote: str | None = None
    for char in type_text:
        if quote is not None:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}" and depth:
            depth -= 1
        elif depth == 0 and char == "=":
            return True
    return False


def _signature_parameter_names(signature: str) -> tuple[list[str], list[str]]:
    """Recover positional names from the signature ``list()`` shows the agent."""

    arguments = mcp_call_arguments(signature)
    if arguments is None:
        return [], []
    _tool_name, rest = _split_python_string(arguments)
    rest = rest.lstrip()
    if rest.startswith(","):
        rest = rest[1:].lstrip()
    if not rest:
        return [], []
    names: list[str] = []
    required: list[str] = []
    for param in _split_top_level_commas(rest):
        name, is_required = _parameter_binding_name(param)
        if not name:
            continue
        names.append(name)
        if is_required:
            required.append(name)
    return names, required


def _normalize_tool_list(raw: object) -> builtins.list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise RuntimeError(
            f"MCP tool list returned {type(raw).__name__}, expected list"
        )
    tools: builtins.list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise RuntimeError(
                f"MCP tool list item {index} returned "
                f"{type(item).__name__}, expected dict"
            )
        item_dict: dict[str, Any] = {str(key): value for key, value in item.items()}
        normalized = _normalize_tool_info(item_dict)
        if normalized["name"]:
            tools.append(normalized)
    return tools


_NEAREST_TOOL_LIMIT = 3
_LISTED_NAME_LIMIT = 20


class MCPToolNotListed(TypeError):
    """``call()`` named a tool the session's ``list()`` rows do not have.

    A ``TypeError`` because the tool name is an argument of ``call()``: the
    refusal crosses to the Agent the way every other argument ``call()`` does
    not accept does. The facts are fields -- the name asked for, every name
    the server lists, and the listed names closest to it -- and the message
    states the closest tools' call forms.
    """

    def __init__(
        self,
        *,
        server_name: str,
        tool: str,
        call_forms: dict[str, str],
    ) -> None:
        self.server_name = server_name
        self.tool = tool
        self.listed = tuple(call_forms)
        self.nearest = tuple(
            difflib.get_close_matches(tool, self.listed, n=_NEAREST_TOOL_LIMIT)
        )
        super().__init__(self._message(call_forms))

    def _message(self, call_forms: dict[str, str]) -> str:
        refusal = (
            f"MCP server {self.server_name!r} lists no tool named {self.tool!r}; "
            "the call was not sent."
        )
        if self.nearest:
            forms = "; ".join(call_forms[name] or name for name in self.nearest)
            return f"{refusal} Closest listed tools: {forms}"
        if not self.listed:
            return f"{refusal} The server lists no tools."
        return f"{refusal} It lists: {clip_list(self.listed, _LISTED_NAME_LIMIT)}"


def _call_forms(handle: MCPHandle) -> dict[str, str]:
    """Each tool the Handle's rows hold, by name, with its call form."""

    return {
        str(tool["name"]): str(tool.get("signature") or "")
        for tool in _named_tool_rows(handle, _normalize_tool_list(handle.mcp_tools))
    }


def _tool_record(handle: MCPHandle, tool_name: str) -> dict[str, Any]:
    for tool in _normalize_tool_list(handle.mcp_tools):
        if tool.get("name") == tool_name:
            return tool
    raise MCPToolNotListed(
        server_name=handle.server_name,
        tool=tool_name,
        call_forms=_call_forms(handle),
    )


def _named_tool_rows(
    handle: MCPHandle, rows: builtins.list[JsonObject]
) -> builtins.list[JsonObject]:
    ctx = get_sandbox_ctx()
    namespace = ctx.namespace_ref
    name = (
        next(
            (
                key
                for key, value in namespace.items()
                if key.isidentifier() and not key.startswith("_") and value is handle
            ),
            "MCPHandle",
        )
        if namespace is not None
        else "MCPHandle"
    )
    return [
        {
            **row,
            "signature": str(row.get("signature", "")).replace(
                "await server.call(", f"await {name}.call(", 1
            ),
        }
        for row in rows
    ]


async def _refresh_tool_rows(handle: MCPHandle) -> None:
    """Ask the server for its tools and keep the rows on the Handle."""

    raw = await get_sandbox_ctx().sys_call(
        "mcp.list",
        {
            "server_name": handle.server_name,
            "session_id": handle.session_id,
        },
    )
    handle.mcp_tools = _normalize_tool_list(raw)


async def _listed_tool_record(handle: MCPHandle, tool_name: str) -> dict[str, Any]:
    """The row ``call()`` binds its arguments against, or the refusal.

    A name the Handle's rows hold is judged without asking the server. A name
    they lack is judged against one fresh listing -- the rows may never have
    been fetched, or the server may have gained the tool since -- and a name
    that listing lacks as well is refused before anything is sent.
    """

    if tool_name not in _call_forms(handle):
        await _refresh_tool_rows(handle)
    return _tool_record(handle, tool_name)


def _bind_mcp_call_arguments(
    tool: dict[str, Any],
    args: tuple[object, ...],
    kwargs: dict[str, Any],
    *,
    tool_name: str,
) -> dict[str, Any]:
    names, required_names = _signature_parameter_names(str(tool.get("signature") or ""))
    if len(args) > len(names):
        raise TypeError(
            f"MCP tool {tool_name!r} received {len(args)} positional arguments, "
            f"but its signature exposes only {len(names)} parameters"
        )
    bound = dict(kwargs)
    for index, value in enumerate(args):
        name = names[index]
        if name in bound:
            raise TypeError(
                f"MCP tool {tool_name!r} argument {name!r} was provided both "
                "positionally and by keyword"
            )
        bound[name] = value
    missing = [name for name in required_names if name not in bound]
    if missing:
        provided = ", ".join(sorted(str(key) for key in bound)) or "none"
        required = ", ".join(required_names) or "none"
        raise TypeError(
            f"MCP tool {tool_name!r} missing required argument(s): "
            f"{', '.join(missing)}. Provided arguments: {provided}. "
            f"Required arguments: {required}."
        )
    return bound


@builtin_handle
class MCPCallHandle(ResultCapability, BaseHandle):
    """Handle for one submitted MCP tool call.

    The server session owns execution.  The call handle is the explicit result
    boundary: server.call(tool_name, **arguments) submits work, and call.get() retrieves the result.
    """

    operation_id: OperationId = Field(frozen=True)
    server_name: str = Field(frozen=True)
    session_id: MCPSessionId = Field(frozen=True)
    tool_name: str = ""
    call_id: str = Field(frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.MCP_CALL,
        handle_type="MCPCallHandle",
        tier=HandleDisclosureTier.RESIDENT,
        catalog_signed_methods=("get",),
        description="Await the result of one asynchronous MCP tool call.",
        visible_prefix=f"{MCP_TOOL_MODULE}.call",
        resource_type="mcp",
        identity_fields=("operation_id", "server_name", "session_id", "call_id"),
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description=(
                        "The call's result as content blocks under 'content'; "
                        "branch on block['type']. A JSON "
                        "object or array result, as structuredContent or JSON "
                        "text, is one 'structured' block, first, and its "
                        "JSON text is not repeated; other text, a JSON scalar "
                        "and invalid JSON are 'text' blocks. Images, audio and "
                        "embedded blobs are saved under "
                        "me.agentdir/mcp/<server_name>/ and named by a "
                        "'resource_link' block (a server's own link keeps its "
                        "uri); no block carries base64, and a file is seen "
                        "only through show(path=...). blocks_not_listed counts "
                        "blocks of an unknown type or media with no data. "
                        "An unready result raises HandleNotReady. "
                        "A tool error raises. A call "
                        "not answered "
                        f"within {MCP_CALL_TIMEOUT_SECONDS:.0f} seconds of being "
                        "submitted raises OperationTimedOut: calls on one "
                        "connection run one at a time, so that time includes "
                        "waiting behind an earlier call; its tool may still "
                        "run on the server, and the connection stays open for "
                        "later calls."
                    ),
                    signature="async def get() -> MCPCallResultDict",
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"operation.result.read"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.EXTERNAL,
                ),
                result_authority=MessageAuthority.EXTERNAL,
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="tool_name", source_key="tool_name"
                    ),
                )
            ),
        ),
    )

    @classmethod
    def result_value(cls, committed: object) -> dict[str, object]:
        # A result recorded before this change is the block list itself.
        if isinstance(committed, list):
            content = committed
            not_listed = 0
        elif isinstance(committed, dict):
            raw_content = committed.get("content", [])
            content = raw_content if isinstance(raw_content, list) else []
            raw_not_listed = committed.get("blocks_not_listed", 0)
            not_listed = raw_not_listed if isinstance(raw_not_listed, int) else 0
        else:
            raise TypeError(
                "MCPCallHandle.get: expected a call result; "
                f"actual_type={type(committed).__name__}"
            )
        payload: dict[str, object] = {
            "content": MCP_CALL_RESULT_BLOCKS.dump_python(
                MCP_CALL_RESULT_BLOCKS.validate_python(content), mode="json"
            )
        }
        if not_listed:
            payload["blocks_not_listed"] = not_listed
        return payload

    class get(HandleTool):
        async def __call__(self) -> dict[str, object]:
            handle = self._handle
            if not isinstance(handle, MCPCallHandle):
                raise TypeError("MCPCallHandle.get called on wrong handle type")
            return MCPCallHandle.result_value(
                await read_async_result(handle, operation_id=str(handle.operation_id))
            )


@builtin_handle
class MCPHandle(SessionHandle):
    """Open MCP server session handle returned by MCPTool.connect().

    Connect creates one MCP session resource in the runtime. Follow-up methods
    resolve that session by durable identity:
      list()          → mcp.list(server_name, session_id)
      call(tool, ...) → mcp.call(server_name, session_id, tool, arguments)
      close()         → mcp.close(session_id)
    """

    server_name: str = Field(frozen=True)
    session_id: MCPSessionId = Field(frozen=True)
    mcp_tools: builtins.list[dict[str, Any]] = Field(default_factory=list)
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type=MCP_HANDLE_TYPE,
        tier=HandleDisclosureTier.RESIDENT,
        catalog_signed_methods=("call", "list"),
        description="List and invoke tools on one connected MCP server session.",
        visible_prefix=MCP_TOOL_MODULE,
        resource_type="mcp",
        identity_fields=("server_name", "session_id"),
        protocols=(
            SessionProtocol(
                close_operation="mcp.close",
                method=handle_method_contract(
                    "close",
                    description="Close this session.",
                    signature="async def close() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"mcp.close"}),
                    effect=ToolEffect.MUTATE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        custom_methods=(
            handle_method_contract(
                "call",
                description="Call a tool by the exact name in this Handle's list() "
                "rows already in the window; positional args map to its "
                "parameters in schema order, keyword args pass through. "
                "A name the server does not list is not sent: the call method raises "
                "TypeError naming the closest listed tools and their call "
                "forms. Returns an MCPCallHandle at once; bind it as call_handle and call "
                "await call_handle.get() in the same block, without checking handle.ready "
                "first. The tool's output schema describes the get method's structured "
                "block, not the call method's return.",
                signature=(
                    "async def call(tool: str, *args: object, **arguments: object) "
                    "-> MCPCallHandle"
                ),
                executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                gist=ToolGist.VALUE,
                return_handle_type="MCPCallHandle",
                kernel_ops=frozenset({"mcp.list", "mcp.call"}),
                # mcp.call delegates to an arbitrary, unknowable remote MCP
                # tool; its real effect is decided outside this codebase, so
                # it is mutating by definition. Do
                # not "fix" this to OBSERVE even if a particular remote tool
                # looks read-only.
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.EXTERNAL,
                secret_inputs=(
                    SecretInput(path="arguments", sink="mcp.call.arguments"),
                ),
            ),
            handle_method_contract(
                "list",
                description="This server's tools with their schemas, one row each. "
                "signature is the tool's JSON Schema as a Python signature "
                '(objects as dicts, arrays as list[...], enums as "a"|"b", '
                "defaults included); structured is its output schema in the "
                "same form; annotations are advisory hints. The signature describes parameters, not executable values: call the Handle you hold with concrete arguments.",
                signature="async def list() -> list[MCPToolDict]",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"mcp.list"}),
                effect=ToolEffect.OBSERVE,
                result_authority=MessageAuthority.EXTERNAL,
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="server_name",
                        source_key="server_name",
                        source=HandleProjectionSource.IDENTITY_ONLY,
                    ),
                )
            ),
        ),
    )

    def serialize(self) -> dict[str, Any]:
        return {
            **super().serialize(),
            "mcp_tools": [dict(tool) for tool in self.mcp_tools],
        }

    class list(HandleTool):
        """List available tools from this MCP server."""

        async def __call__(self) -> builtins.list[dict[str, Any]]:
            handle = _require_mcp_handle(self._handle)
            if not handle.mcp_tools:
                await _refresh_tool_rows(handle)
            return _named_tool_rows(handle, _normalize_tool_list(handle.mcp_tools))

        @staticmethod
        def build_handle_method_data(
            handle: MCPHandle,
            _parsed_args: JsonObject,
        ) -> JsonObject:
            return {
                "server_name": handle.server_name,
                "session_id": handle.session_id,
            }

        @staticmethod
        def finalize_handle_method_result(
            handle: MCPHandle,
            result: object,
        ) -> builtins.list[dict[str, Any]]:
            tools = _normalize_tool_list(result)
            handle.mcp_tools = tools
            return _named_tool_rows(handle, tools)

    class call(HandleTool):
        """Submit a named tool call on the MCP server and return one call handle row."""

        async def __call__(
            self,
            tool: str,
            *args: object,
            **arguments: object,
        ) -> MCPCallHandle:
            if not isinstance(tool, str):
                raise TypeError("MCPHandle.call: tool must be str")
            handle = _require_mcp_handle(self._handle)
            tool_record = await _listed_tool_record(handle, tool)
            bound_arguments = _bind_mcp_call_arguments(
                tool_record, args, arguments, tool_name=tool
            )
            ctx = get_sandbox_ctx()
            result = await ctx.sys_call(
                "mcp.call",
                {
                    "server_name": handle.server_name,
                    "tool": tool,
                    "arguments": bound_arguments,
                    "session_id": handle.session_id,
                },
            )
            if not isinstance(result, dict):
                raise RuntimeError(
                    f"MCP call start returned {type(result).__name__}, expected dict"
                )
            call_id = str(result.get("call_id") or "")
            if not call_id:
                raise RuntimeError("MCP call start did not return a call_id")
            return MCPCallHandle(
                operation_id=OperationId(str(result.get("operation_id") or "")),
                server_name=handle.server_name,
                session_id=handle.session_id,
                tool_name=tool,
                call_id=call_id,
            )


@builtin_tool(module=MCP_TOOL_MODULE)
class MCPListTool(Tool):
    """List effective MCP server connection entries for this Task."""

    contract = tool_contract(
        name="list",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"mcp.list_configured"}),
        ),
        description=(
            "List available MCP servers. origin='ownerless' means configured by the person; origin='package' means supplied by a Plugin. Use each connect_id with mcp.connect."
        ),
        signature="await mcp.list() -> list[MCPServerDict]",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self) -> list[dict[str, object]]:
        result = await self._ctx.sys_call("mcp.list_configured", {})
        if not isinstance(result, list):
            raise ValueError("mcp.list: expected a list of server descriptors")
        return [
            MCPServerDescriptor.model_validate(item).model_dump(mode="json")
            for item in result
        ]


@builtin_tool(module=MCP_TOOL_MODULE)
class MCPRegisterTool(Tool):
    """Register a user-provided HTTP MCP server in this Agent's own space."""

    contract = tool_contract(
        name="register",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"mcp.register"}),
        ),
        description=(
            "Add an HTTP MCP server the user gave by URL to this Agent's own "
            "space under name, which becomes its connect_id. It adds a new "
            "server and never changes one already listed. The server is listed "
            "by mcp.list() and connectable from this Agent's next execution, as "
            "available_from states. Query parameters require explicit classification: "
            "query_credentials={} declares all values public; map credential parameter "
            "names to stored OpaqueSecretRefs to substitute them only after approval. "
            "userinfo explicitly distinguishes public text from stored credential refs. "
            "Keep passwords and tokens in those refs. For example query_credentials={'key': access_ref} replaces each occurrence of key; leave its URL value empty. Public userinfo is {'kind': 'text', 'value': 'public-name'}. To use the new server, end this execution with await suspend(timeout=1), then connect after continuing."
        ),
        signature=(
            "await mcp.register(name: str, url: str, *, query_credentials: dict[str, OpaqueSecretRef] | None = None, userinfo: MCPUrlUserinfoDict | None = None) -> "
            '{"connect_id": str, "url": str, "scope": Literal[\'context\'], '
            "\"available_from\": Literal['next_execution']}"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        availability=OWN_SPACE,
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        name: str,
        url: SensitiveText,
        *,
        query_credentials: dict[str, OpaqueSecretRef] | None = None,
        userinfo: McpUrlUserinfo | None = None,
    ) -> dict[str, object]:
        request = ContextRegisterMcpServerRequest(
            name=name, url=url, query_credentials=query_credentials, userinfo=userinfo
        )
        result = await self._ctx.sys_call(
            "mcp.register", request.model_dump(mode="json", exclude_none=True)
        )
        return McpServerRegistration.model_validate(result).model_dump(mode="json")


@builtin_tool(module=MCP_TOOL_MODULE)
class MCPTool(Tool):
    """Connect to external MCP (Model Context Protocol) servers at runtime.

    Injected as ``mcp`` in the sandbox namespace.

    Primary entry-point is ``mcp.connect()`` when you do not hold a session
    for that server::

        brave_mcp = await mcp.connect('brave')
        brave_search_call = await brave_mcp.call('brave_web_search', query='perdura asyncio')
        brave_search_blocks = await brave_search_call.get()
        await brave_mcp.close()

        async with await mcp.connect('github') as github_mcp:
            github_issues_call = await github_mcp.call('list_issues', owner='octocat', repo='hello-world')
            github_issue_blocks = await github_issues_call.get()
    """

    contract = tool_contract(
        name="connect",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"mcp.connect"}),
        ),
        description="Open a session to a configured server; name is a connect_id "
        "from mcp.list(). A live MCPHandle you already hold is that "
        "session, so connecting again is not needed. The Handle is also an async context "
        "manager that closes on exit.",
        signature="await mcp.connect(name: str) -> MCPHandle",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type=MCP_HANDLE_TYPE,
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def connect(
        self,
        name: str,
    ) -> MCPHandle:
        """Open one configured MCP server by name and return a handle.

        Args:
            name: label for this session (used in logs and debug output)

        """
        result = await self._ctx.sys_call(
            "mcp.connect",
            {"connect_id": name},
        )
        if not isinstance(result, dict):
            raise RuntimeError("mcp.connect: expected dict result from mcp.connect")
        session_id_raw = result.get("session_id")
        if not isinstance(session_id_raw, str) or not session_id_raw:
            raise RuntimeError("mcp.connect: missing session_id from mcp.connect")
        session_id = MCPSessionId(session_id_raw)
        handle = MCPHandle(
            server_name=name,
            session_id=session_id,
        )
        handle.mark_session_live()
        return handle

    async def __call__(
        self,
        name: str,
    ) -> MCPHandle:
        return await self.connect(name=name)


_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)
