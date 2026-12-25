"""MCPSessionResource and MCPDriver — driver for MCP server connections.

Reached through named typed kernel ops that carry only the durable session
identity (server_name / session_id). The driver resolves committed ``tool_mcp``
configuration to process arguments inside the host whenever a live session must
be opened or restored:

  sys_call("mcp.connect",  {connect_id})                 → {session_id}
  sys_call("mcp.list_configured", {})                   → server descriptors
  sys_call("mcp.list",     {server_name, session_id})    → tool descriptors
  sys_call("mcp.call",     {server_name, session_id, tool, arguments}) → {call_id}
  sys_call("mcp.close",    {session_id})                  → close session
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import (
    Annotated,
    Any,
    ClassVar,
    Literal,
    NamedTuple,
    Protocol,
    runtime_checkable,
)

from loguru import logger
from perdura.abi.execution.agent_failure import (
    CallOutcome,
    OperationRefused,
    call_failure_sentence,
    call_label,
    call_outcome_sentence,
    failure_clause,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    ContextHostOperation,
    ContextRegisterMcpServerRequest,
    require_context_operations,
)
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import (
    build_syscall_error,
    expected_syscall_error,
)
from perdura.abi.execution.held_grant import HeldObservation, grant_held_resource
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.run_owned_operations import (
    RunOwnedOperationContext,
    RunOwnedOperationPort,
    require_run_owned_operations,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.verified_route import (
    GrantedObject,
    RefusalKind,
    admitted_object,
)
from perdura.abi.json import (
    JsonObject,
    JsonValue,
    is_string_object_dict,
    is_string_object_mapping,
    validate_json_object_projection,
    validate_json_value,
)
from perdura.abi.plugin.gateway import IngressQueueConfig, QueueBackpressurePolicy
from perdura.abi.plugin.host_cli import HostCliExecutorPort
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.implementation import PluginImplementationResolver
from perdura.abi.plugin.mcp_endpoint import (
    PreparedMcpHttpEndpoint,
    prepare_mcp_http_endpoint,
    prepare_mcp_stdio_endpoint,
)
from perdura.abi.plugin.mcp_oauth import (
    McpOAuthAuthorizationRequired,
    McpOAuthTransportAuthorization,
    McpSignIn,
)
from perdura.abi.plugin.mcp_runtime import (
    ExternalToolRuntimeConfig,
    MCPRuntimeServerConfig,
)
from perdura.abi.plugin.mcp_tool_row import McpToolRow, mcp_call_signature
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    McpServerPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
    SecretBindingPermissionObject,
)
from perdura.abi.plugin.resource_driver import (
    FDResource,
    HeldResource,
    ResourceDriver,
)
from perdura.abi.plugin.runtime_settings import (
    CodexAppPackageServer,
    McpCredentialBinding,
    McpPackageServer,
    MCPServerConfig,
    McpTransport,
    RuntimeConfigSecretBindingMetadataPort,
    ScopedToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.secret_binding_permission import (
    owned_secret_requirements,
    secret_binding_object,
    secret_reference_requirements,
)
from perdura.abi.plugin.secret_boundary import boundary_credentials, filled_arguments
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.abi.plugin.security import (
    NamedSecretBindings,
    SecretBindingMetadata,
    SecretBindingMetadataReader,
    SecretMask,
    SecretResolverPort,
    contains_secret_reference,
    secret_mask,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleOperationSubmission,
    McpCallIdentity,
)
from perdura.abi.tool.handle_status import SessionState
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.abi.tool.results import KernelError
from perdura.plugins.builtin.mcp.config_models import (
    MCPServerDescriptor,
    MCPServerOrigin,
)
from perdura.plugins.builtin.mcp.identities import (
    MCP_HANDLE_TYPE,
    MCP_TOOL_MODULE,
    MCPSessionId,
)
from perdura.plugins.builtin.mcp.runtime_settings import (
    ResolvedMCPTransport,
    materialize_mcp_runtime_server,
    mcp_declared_server_status,
    read_mcp_runtime_settings,
    resolve_prepared_mcp_runtime_server,
)
from perdura.plugins.builtin.mcp.session_credentials import (
    SessionCredentials,
    bearer_token,
)
from perdura.plugins.builtin.mcp.sessions import (
    EXTERNAL_TOOL_SESSIONS,
    ExternalToolCallResult,
    ExternalToolSessionOpener,
)
from perdura.plugins.gateway.common.ingress_queue import enqueue_with_policy
from perdura.plugins.tool.handle_completion_tasks import (
    CompletionSettlement,
    HandleCompletionTasks,
    HandleOperationCancelled,
    await_operation_outcome,
)
from perdura.plugins.tool.private_files import save_bytes_to_private
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import ContextId, RunId
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from returns.result import Failure

_DEFAULT_QUEUE_CONFIG = IngressQueueConfig(
    maxsize=256,
    backpressure_policy=QueueBackpressurePolicy.BLOCK,
)

MCP_CALL_TIMEOUT_SECONDS = 300.0
"""How long one MCP tool call has, from its submission to its terminal state."""

_MCP_LIST_CEILING = SyscallCeiling.SETTLE
"""One round trip to a server the runtime does not own."""


class MCPCallNotFound(KernelError):
    """MCP call lookup by call_id returned no pending call."""


class MCPSessionClosed(ResourceClosed):
    """Operation was attempted on a closed MCP session.

    `detail` is the developer-facing note; the Agent reads the one closed-resource
    sentence.
    """

    def __init__(
        self, detail: str = "", *, reason: SessionState = SessionState.CLOSED
    ) -> None:
        self.detail = detail
        super().__init__(resource="mcp_session", reason=reason)


class MCPSessionNotRunning(KernelError):
    """MCP worker task is no longer running."""


class MCPServerRegisteredForNextExecution(KernelError):
    """A server this Context registered after the current execution was admitted.

    An execution keeps the configuration it was admitted with, so the entry is
    connectable from the caller's next execution.
    """

    def __init__(self, connect_id: str) -> None:
        super().__init__(
            "MCP server registered after this execution was admitted; "
            f"connect_id={connect_id!r}"
        )
        self.connect_id = connect_id

    @property
    def agent_sentence(self) -> str:
        return (
            f"{self.connect_id} is registered and becomes connectable in this "
            "Agent's next execution; this execution keeps the servers it started with."
        )


def _registered_url(ctx: StepKernelCtx, name: str) -> str | None:
    """The URL the latest succeeded `mcp.register` of this Context gave a name.

    A connection opened outside an admitted Step, such as eager activation at
    Run start, holds no Operation record, so nothing it opens was registered.
    """

    if not isinstance(ctx, RunOwnedOperationContext):
        return None
    urls = [
        str(record.request.arguments.get("url")).strip()
        for record in ctx.run_owned_operations.handle_operation_records()
        if record.request.name == ContextHostOperation.REGISTER_MCP_SERVER.value
        and record.outcome is OperationOutcome.SUCCEEDED
        and record.context_id == ctx.context_id
        and isinstance(record.request.arguments, dict)
        and record.request.arguments.get("name") == name
    ]
    return urls[-1] if urls else None


_MCP_REPORTED_KEYS = ("error", "message")
_MCP_REPORTED_LIMIT = 300


class MCPToolReturnedError(KernelError):
    """MCP server returned an error result for a tool call.

    An expected failure (EXPFAIL-MCP-001): it carries the tool name and the
    result payload, and states one plain sentence from them -- the tool and what
    it reported -- while `str(error)` keeps the whole payload for the developer.
    """

    def __init__(
        self, message: str, *, tool_name: str, payload: Sequence[JsonObject]
    ) -> None:
        super().__init__(message)
        self.tool_name = tool_name
        self.payload = payload

    @property
    def agent_sentence(self) -> str:
        reported = clip_cell(
            " ".join(_reported_message(self.payload).split()),
            _MCP_REPORTED_LIMIT,
            at_word=True,
        )
        return f"{self.tool_name} returned an error: {reported}"


def _masked_mcp_exception(error: Exception, mask: SecretMask) -> Exception:
    """Keep external failures useful without returning substituted credentials."""
    if not mask:
        return error
    if isinstance(error, MCPToolReturnedError):
        return MCPToolReturnedError(
            mask.text(str(error)),
            tool_name=mask.text(error.tool_name),
            payload=tuple(
                validate_json_object_projection(
                    mask.json(block), location="masked MCP error"
                )
                for block in error.payload
            ),
        )
    safe = mask.text(str(error))
    if safe == str(error):
        return error
    return RuntimeError(mask.text(f"{type(error).__name__}: {error}"))


def _mask_mcp_call_result(result: object, mask: SecretMask) -> JsonValue:
    validated = validate_json_value(result, location="mcp.call.result")
    if not mask:
        return validated
    return mask.json(validated)


def _reported_message(blocks: Sequence[JsonObject]) -> str:
    """What an MCP tool reported, in a fixed order.

    A string under `error` or `message` in the structured block, then in the
    joined text parsed as a JSON object, then the first non-empty line of
    that text, then the fixed words `no message`.
    """

    for block in blocks:
        if block.get("type") == MCPContentBlockType.STRUCTURED:
            found = _reported_string(block.get("structured"))
            if found is not None:
                return found
    text = _joined_text(blocks)
    try:
        parsed = json.loads(text) if text else None
    except ValueError:
        parsed = None
    found = _reported_string(parsed)
    if found is not None:
        return found
    return text.strip() or "no message"


def _reported_string(fields: object) -> str | None:
    if not isinstance(fields, Mapping):
        return None
    for key in _MCP_REPORTED_KEYS:
        value = fields.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


class _MCPRequestOperation(StrEnum):
    LIST = "list"
    CALL = "call"
    CLOSE = "close"


class _MCPRequest(NamedTuple):
    op: _MCPRequestOperation
    payload: dict[str, Any]
    future: asyncio.Future[Any]
    # When the session stops waiting for the server's answer to this request.
    deadline: LocalDeadline
    authorize: Callable[[], Awaitable[None]] | None = None
    # Awaited by the worker once it has taken a call off the queue and is about
    # to send it; the Operation is recorded as executing only from here.
    dispatch: Callable[[], Awaitable[None]] | None = None


def _list_deadline() -> LocalDeadline:
    seconds = _MCP_LIST_CEILING.seconds
    if seconds is None:
        raise ValueError(
            "mcp.list needs a bounded ceiling to stop waiting for its server; "
            f"ceiling={_MCP_LIST_CEILING.value!r}"
        )
    return LocalDeadline(asyncio.get_running_loop().time() + seconds)


class MCPContentBlockType(StrEnum):
    STRUCTURED = "structured"
    TEXT = "text"
    RESOURCE_LINK = "resource_link"
    RESOURCE = "resource"


class MCPStructuredBlock(BaseModel):
    """The call's JSON object or array, always the first block when present."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal[MCPContentBlockType.STRUCTURED]
    structured: JsonObject | list[JsonValue]


class MCPTextBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal[MCPContentBlockType.TEXT]
    text: str


class MCPResourceLinkBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal[MCPContentBlockType.RESOURCE_LINK]
    uri: str
    name: str


class MCPResourceBlock(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal[MCPContentBlockType.RESOURCE]
    resource: JsonObject


MCPContentBlock = Annotated[
    MCPStructuredBlock | MCPTextBlock | MCPResourceLinkBlock | MCPResourceBlock,
    Field(discriminator="type"),
]
MCP_CALL_RESULT_BLOCKS: TypeAdapter[list[MCPContentBlock]] = TypeAdapter(
    list[MCPContentBlock]
)
"""The one validator of the content blocks ``await MCPCallHandle`` returns."""


class MCPCallResult(BaseModel):
    """What ``await MCPCallHandle`` returns: the kept blocks, and how many were dropped."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: list[MCPContentBlock]
    blocks_not_listed: int = 0


def _extension_for_mime(mime_type: str) -> str:
    guessed = mimetypes.guess_extension(mime_type)
    return guessed.lstrip(".") if guessed else "bin"


def _joined_text(blocks: Sequence[JsonObject]) -> str:
    parts: list[str] = []
    for block in blocks:
        text = block.get("text")
        if block.get("type") == "text" and isinstance(text, str):
            parts.append(text)
    return "\n".join(parts)


class _NotStructured(NamedTuple):
    """A text block that is not a JSON object or array."""


_NOT_STRUCTURED = _NotStructured()


def _parsed_structure(block: Mapping[str, object]) -> JsonValue | _NotStructured:
    text = block.get("text")
    if block.get("type") != MCPContentBlockType.TEXT or not isinstance(text, str):
        return _NOT_STRUCTURED
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return _NOT_STRUCTURED
    if isinstance(parsed, (dict, list)):
        return validate_json_value(parsed, location="mcp.call.content.text")
    return _NOT_STRUCTURED


def _structured_value(
    server_content: object, blocks: Sequence[JsonObject]
) -> JsonValue | _NotStructured:
    """The server object, otherwise the first text block's JSON object or array."""

    if isinstance(server_content, (dict, list)):
        return validate_json_value(
            server_content, location="mcp.call.structuredContent"
        )
    for block in blocks:
        parsed = _parsed_structure(block)
        if not isinstance(parsed, _NotStructured):
            return parsed
    return _NOT_STRUCTURED


def _materialized_resource_link(
    *,
    private_root: Path,
    server_name: str,
    mime_type: str,
    data_b64: str,
) -> dict[str, object]:
    path = save_bytes_to_private(
        private_root=str(private_root),
        subdir=f"mcp/{server_name}",
        stem="mcp",
        extension=_extension_for_mime(mime_type),
        b64_data=data_b64,
    )
    return {"type": "resource_link", "uri": path, "name": Path(path).name}


def _kept_resource_link(block: Mapping[str, object]) -> dict[str, object] | None:
    uri = block.get("uri")
    if not isinstance(uri, str) or not uri:
        return None
    name = block.get("name")
    return {
        "type": "resource_link",
        "uri": uri,
        "name": name
        if isinstance(name, str) and name
        else uri.rstrip("/").rsplit("/", 1)[-1] or uri,
    }


def _embedded_resource_block(
    block: Mapping[str, object],
    *,
    private_root: Path,
    server_name: str,
) -> dict[str, object] | None:
    resource = block.get("resource")
    if not isinstance(resource, Mapping):
        return None
    blob = resource.get("blob")
    mime = resource.get("mimeType")
    mime_type = mime if isinstance(mime, str) and mime else "application/octet-stream"
    if isinstance(blob, str):
        return _materialized_resource_link(
            private_root=private_root,
            server_name=server_name,
            mime_type=mime_type,
            data_b64=blob,
        )
    text = resource.get("text")
    uri = resource.get("uri")
    if not isinstance(text, str) or not isinstance(uri, str) or not uri:
        return None
    kept: dict[str, object] = {"uri": uri, "text": text}
    if isinstance(mime, str) and mime:
        kept["mimeType"] = mime
    return {"type": "resource", "resource": kept}


def _project_content_block(
    block: Mapping[str, object],
    *,
    private_root: Path,
    server_name: str,
) -> dict[str, object] | None:
    block_type = block.get("type")
    if block_type == "text" and isinstance(block.get("text"), str):
        return {"type": "text", "text": block["text"]}
    if block_type in {"image", "audio"}:
        data = block.get("data")
        mime = block.get("mimeType")
        if isinstance(data, str) and isinstance(mime, str) and mime:
            return _materialized_resource_link(
                private_root=private_root,
                server_name=server_name,
                mime_type=mime,
                data_b64=data,
            )
        return None
    if block_type == "resource_link":
        return _kept_resource_link(block)
    if block_type == "resource":
        return _embedded_resource_block(
            block, private_root=private_root, server_name=server_name
        )
    return None


def _agent_content_blocks(
    content: tuple[JsonObject, ...] | list[object],
    *,
    private_root: Path,
    server_name: str,
) -> tuple[list[JsonObject], int]:
    projected: list[JsonObject] = []
    not_listed = 0
    for block in content:
        if not is_string_object_mapping(block):
            not_listed += 1
            continue
        agent_block = _project_content_block(
            block, private_root=private_root, server_name=server_name
        )
        if agent_block is None:
            not_listed += 1
            continue
        projected.append(
            validate_json_object_projection(agent_block, location="mcp.call.content")
        )
    return projected, not_listed


def _normalize_call_result_payload(
    result: ExternalToolCallResult, *, private_root: Path, server_name: str
) -> dict[str, object]:
    """The value awaiting the Handle returns: structured data once, first."""

    content, not_listed = _agent_content_blocks(
        result.content, private_root=private_root, server_name=server_name
    )
    structured = _structured_value(result.structured_content, content)
    if isinstance(structured, _NotStructured):
        blocks: list[JsonObject] = content
    else:
        blocks = [
            {"type": MCPContentBlockType.STRUCTURED.value, "structured": structured},
            *(block for block in content if _parsed_structure(block) != structured),
        ]
    payload: dict[str, object] = {
        "content": MCP_CALL_RESULT_BLOCKS.dump_python(
            MCP_CALL_RESULT_BLOCKS.validate_python(blocks), mode="json"
        )
    }
    if not_listed:
        payload["blocks_not_listed"] = not_listed
    return payload


_SCALAR_SCHEMA_TYPES = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "null": "None",
}


def _python_literal(value: object) -> str:
    if value is None:
        return "None"
    if isinstance(value, bool):
        return "True" if value else "False"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_python_literal(item) for item in value) + "]"
    if isinstance(value, Mapping):
        inner = ", ".join(
            f"{json.dumps(str(key), ensure_ascii=False)}: {_python_literal(item)}"
            for key, item in value.items()
        )
        return "{" + inner + "}"
    return repr(value)


def _resolve_json_pointer(
    root: Mapping[str, object], ref: str
) -> Mapping[str, object] | None:
    if not ref.startswith("#/"):
        return None
    node: object = root
    for raw_part in ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not is_string_object_mapping(node) or part not in node:
            return None
        node = node[part]
    if is_string_object_mapping(node):
        return node
    return None


def _render_schema(
    schema: object, root: Mapping[str, object], stack: tuple[str, ...]
) -> str:
    if not is_string_object_mapping(schema):
        return "any"
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref:
        name = ref.rsplit("/", 1)[-1] or ref
        if ref in stack:
            return name
        target = _resolve_json_pointer(root, ref)
        if target is None:
            return name
        return _render_schema(target, root, (*stack, ref))
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return "|".join(_python_literal(item) for item in enum)
    if "const" in schema:
        return _python_literal(schema["const"])
    for combiner in ("anyOf", "oneOf"):
        arms = schema.get(combiner)
        if isinstance(arms, list) and arms:
            return " | ".join(_render_schema(arm, root, stack) for arm in arms)
    all_of = schema.get("allOf")
    if isinstance(all_of, list) and all_of:
        arms: list[object] = []
        for arm in all_of:
            arms.append(arm)
        merged = _merge_all_of(arms, root, stack)
        if merged is not None:
            return _render_schema(merged, root, stack)
        return " | ".join(_render_schema(arm, root, stack) for arm in all_of)
    schema_type = schema.get("type")
    if isinstance(schema_type, list) and schema_type:
        return " | ".join(
            _render_schema({"type": item}, root, stack)
            if isinstance(item, str)
            else _render_schema(item, root, stack)
            for item in schema_type
        )
    if schema_type == "array" or "prefixItems" in schema or "items" in schema:
        return _render_array(schema, root, stack)
    if _is_object_schema(schema):
        return _render_object(schema, root, stack)
    if isinstance(schema_type, str):
        return _SCALAR_SCHEMA_TYPES.get(schema_type, "any")
    return "any"


def _is_object_schema(schema: Mapping[str, object]) -> bool:
    if schema.get("type") == "object":
        return True
    if isinstance(schema.get("properties"), dict):
        return True
    additional = schema.get("additionalProperties")
    return isinstance(additional, dict) or additional is False


def _render_parameters(
    schema: Mapping[str, object], root: Mapping[str, object], stack: tuple[str, ...]
) -> str:
    properties = schema.get("properties")
    if not is_string_object_dict(properties):
        return ""
    required_raw = schema.get("required")
    required = (
        {item for item in required_raw if isinstance(item, str)}
        if isinstance(required_raw, list)
        else set()
    )
    parts: list[str] = []
    for name, info in properties.items():
        rendered = _render_schema(info, root, stack)
        # A default already says the parameter is optional; `?` marks only an
        # optional parameter that has none.
        if is_string_object_dict(info) and "default" in info:
            parts.append(f"{name}: {rendered} = {_python_literal(info['default'])}")
        elif str(name) in required:
            parts.append(f"{name}: {rendered}")
        else:
            parts.append(f"{name}?: {rendered}")
    return ", ".join(parts)


def _render_object(
    schema: Mapping[str, object], root: Mapping[str, object], stack: tuple[str, ...]
) -> str:
    parameters = _render_parameters(schema, root, stack)
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        extra = _render_schema(additional, root, stack)
        parameters = f"{parameters}, **: {extra}" if parameters else f"str: {extra}"
    if parameters:
        return f"dict[{parameters}]"
    return "dict"


def _render_array(
    schema: Mapping[str, object], root: Mapping[str, object], stack: tuple[str, ...]
) -> str:
    prefix = schema.get("prefixItems")
    if isinstance(prefix, list) and prefix:
        inner = ", ".join(_render_schema(item, root, stack) for item in prefix)
        return f"tuple[{inner}]"
    items = schema.get("items")
    if isinstance(items, list) and items:
        inner = ", ".join(_render_schema(item, root, stack) for item in items)
        return f"tuple[{inner}]"
    if isinstance(items, Mapping):
        return f"list[{_render_schema(items, root, stack)}]"
    return "list[any]"


def _merge_all_of(
    arms: Sequence[object], root: Mapping[str, object], stack: tuple[str, ...]
) -> dict[str, object] | None:
    properties: dict[str, object] = {}
    required: list[str] = []
    for arm in arms:
        resolved: object = arm
        if is_string_object_mapping(arm):
            ref = arm.get("$ref")
            if isinstance(ref, str) and ref and ref not in stack:
                target = _resolve_json_pointer(root, ref)
                if target is not None:
                    resolved = target
        if not is_string_object_mapping(resolved) or not _is_object_schema(resolved):
            return None
        arm_properties = resolved.get("properties")
        if is_string_object_dict(arm_properties):
            properties.update(arm_properties)
        arm_required = resolved.get("required")
        if isinstance(arm_required, list):
            required.extend(item for item in arm_required if isinstance(item, str))
    if not properties:
        return None
    merged: dict[str, object] = {
        "type": "object",
        "properties": properties,
        "required": required,
    }
    return merged


def render_mcp_call_signature(name: str, schema: Mapping[str, object]) -> str:
    """Render one MCP tool as the call the agent actually writes."""

    parameters = _render_parameters(schema, schema, ())
    return mcp_call_signature(name, parameters)


def render_json_schema(schema: Mapping[str, object]) -> str:
    """Render one JSON Schema value the same way a signature renders a parameter."""

    return _render_schema(schema, schema, ())


def _schema_mapping(tool: Mapping[str, Any], *keys: str) -> dict[str, object] | None:
    for key in keys:
        value = tool.get(key)
        if is_string_object_dict(value):
            return value
    return None


def _project_listed_tool(tool: Mapping[str, Any]) -> dict[str, object]:
    """One agent-facing tool row with a fixed key set.

    The input schema is not a field of the row. The same projection is applied
    again to a row the Handle cached, so an already-rendered ``structured``
    line is kept.
    """

    name = str(tool.get("name") or "")
    description = str(tool.get("description") or "")
    schema = _schema_mapping(tool, "input_schema", "inputSchema") or {}
    signature = str(tool.get("signature") or "")
    if schema or not signature:
        signature = render_mcp_call_signature(name, schema)
    advisory = _advisory_annotations(dict(tool))
    return McpToolRow.model_validate(
        {
            "name": name,
            "description": description,
            "signature": signature,
            "structured": _rendered_output_schema(tool),
            "annotations": advisory or None,
        }
    ).model_dump()


def _rendered_output_schema(tool: Mapping[str, object]) -> str | None:
    output = _schema_mapping(tool, "output_schema", "outputSchema")
    if output is not None:
        return render_json_schema(output)
    already_rendered = tool.get("structured")
    return already_rendered if isinstance(already_rendered, str) else None


_TOOL_ANNOTATION_FIELDS: tuple[str, ...] = (
    "title",
    "readOnlyHint",
    "destructiveHint",
    "idempotentHint",
    "openWorldHint",
)


def _advisory_annotations(tool: dict[str, Any]) -> dict[str, object]:
    """Project MCP's advisory ``annotations`` object without upgrading it.

    The MCP specification states annotations may be inaccurate and must never
    back a security decision; this only makes already-available wire metadata
    visible, it does not change ``mcp.call``'s ToolEffect.MUTATE classification.
    """
    annotations = tool.get("annotations")
    if not isinstance(annotations, dict):
        return {}
    return {
        field: annotations[field]
        for field in _TOOL_ANNOTATION_FIELDS
        if field in annotations and annotations[field] is not None
    }


def _type_name(value: object) -> str:
    return type(value).__name__


def _required_nonempty_str(
    args: dict[str, Any],
    key: str,
    *,
    context: str,
) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise TypeError(
            f"{context} {key} must be a non-empty str, got {_type_name(value)}"
        )
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{context} {key} must be a non-empty str")
    return normalized


async def _mcp_session_worker(
    *,
    config: ExternalToolRuntimeConfig,
    queue: asyncio.Queue[_MCPRequest],
    ready: asyncio.Future[None],
    host_cli_executor: HostCliExecutorPort | None,
    sessions: ExternalToolSessionOpener,
    credentials: SessionCredentials,
    authorize: Callable[[], Awaitable[None]] | None = None,
) -> None:
    stack = AsyncExitStack()
    revoked: asyncio.Future[Exception] = asyncio.get_running_loop().create_future()
    request: _MCPRequest | None = None

    async def take_request() -> _MCPRequest:
        # Record ownership as soon as the dequeue succeeds. The transport can
        # cancel the worker before it resumes from the revocation wait.
        nonlocal request
        request = await queue.get()
        return request

    async def until_revoked[Result](awaitable: Awaitable[Result]) -> Result:
        """Await *awaitable*, unless the connection's authority is withdrawn."""
        task = asyncio.ensure_future(awaitable)
        try:
            await asyncio.wait({task, revoked}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            raise revoked.result()
        finally:
            if not task.done():
                # Stopping the abandoned request must not delay ending the
                # connection; its outcome is deliberately never read.
                task.add_done_callback(
                    lambda done: done.cancelled() or done.exception()
                )
                task.cancel()

    def end_session(error: Exception) -> None:
        if not revoked.done():
            revoked.set_result(error)

    credentials.end_session = end_session
    try:
        if authorize is not None:
            await authorize()
        open_session = partial(sessions.open_external_tool_session, config)
        if host_cli_executor is not None:
            open_session = partial(open_session, host_cli_executor=host_cli_executor)
        if authorize is not None and _is_remote_mcp(config):
            # The transport's own reconnects, resumed streams and answers to
            # server messages are this connection's background traffic: each
            # request re-proves the owning Context's current permission, and
            # the first refusal ends the connection.
            async def guard() -> None:
                try:
                    await authorize()
                except Exception as refusal:
                    logger.debug(
                        f"[mcp] background traffic refused name={config.name!r}: "
                        f"{type(refusal).__name__}"
                    )
                    end_session(refusal)
                    raise

            open_session = partial(open_session, authorize=guard)
        if credentials.token is not None:
            open_session = partial(open_session, credentials=credentials)
        session = await stack.enter_async_context(open_session())
        if authorize is not None:
            await authorize()
        await until_revoked(session.initialize())
        if not ready.done():
            ready.set_result(None)
        logger.debug(
            f"[mcp] session opened name={config.name!r} "
            f"provider={type(config).__name__!r}"
        )

        while True:
            request = await until_revoked(take_request())
            if request.op is _MCPRequestOperation.CLOSE:
                break
            if request.future.cancelled():
                continue
            try:
                if request.authorize is not None:
                    await request.authorize()
                if request.dispatch is not None:
                    await request.dispatch()
                if request.op is _MCPRequestOperation.LIST:
                    async with asyncio.timeout_at(request.deadline.monotonic_at):
                        tools = await until_revoked(session.list_tools())
                    request.future.set_result(tools)
                elif request.op is _MCPRequestOperation.CALL:
                    async with asyncio.timeout_at(request.deadline.monotonic_at):
                        result = await until_revoked(
                            session.call_tool(
                                str(request.payload["tool_name"]),
                                dict(request.payload["arguments"]),
                            )
                        )
                    private_root = request.payload["private_root"]
                    if not isinstance(private_root, Path):
                        raise TypeError(
                            "[mcp] call request missing a private_root Path; "
                            f"actual_type={type(private_root).__name__}"
                        )
                    payload = _normalize_call_result_payload(
                        result,
                        private_root=private_root,
                        server_name=config.name,
                    )
                    if result.is_error:
                        content = payload.get("content", [])
                        blocks: list[JsonObject] = []
                        if isinstance(content, list):
                            for item in content:
                                if is_string_object_dict(item):
                                    blocks.append(
                                        validate_json_object_projection(
                                            item, location="mcp.call.error"
                                        )
                                    )
                        raise MCPToolReturnedError(
                            f"MCP tool error: {blocks}",
                            tool_name=str(request.payload["tool_name"]),
                            payload=blocks,
                        )
                    request.future.set_result(payload)
            except Exception as exc:
                if not request.future.done():
                    request.future.set_exception(
                        _masked_mcp_exception(exc, credentials.mask)
                    )
    except Exception as exc:
        safe_error = (
            exc
            if revoked.done() and exc is revoked.result()
            else _masked_mcp_exception(exc, credentials.mask)
        )
        if not ready.done():
            ready.set_exception(safe_error)
        raise safe_error from None
    finally:
        try:
            await stack.aclose()
        except Exception as exc:
            # A failed transport cancels the handshake or the call awaiting it,
            # and what failed it arrives only here: whoever waits is told.
            if not ready.done():
                ready.set_exception(exc)
            if request is not None and not request.future.done() and not revoked.done():
                request.future.set_exception(
                    _masked_mcp_exception(exc, credentials.mask)
                )
            logger.warning(
                credentials.mask.text(
                    f"[mcp] session close error name={config.name!r}: {type(exc).__name__}: {exc}"
                )
            )
        finally:
            pending = [] if request is None else [request]
            while True:
                try:
                    pending.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            for outstanding in pending:
                if not outstanding.future.done():
                    if outstanding.op is _MCPRequestOperation.CLOSE:
                        outstanding.future.set_result(None)
                    else:
                        outstanding.future.set_exception(
                            revoked.result()
                            if revoked.done()
                            else MCPSessionClosed(
                                f"MCP session {config.name!r} is closed"
                            )
                        )


def _is_remote_mcp(config: ExternalToolRuntimeConfig) -> bool:
    return isinstance(config, MCPRuntimeServerConfig) and (
        config.transport is not McpTransport.STDIO
    )


@runtime_checkable
class MCPSessionIdentity(FDResource, Protocol):
    """Structural contract for resources returned by `MCPDriver.open`.

    The kernel-op layer above the `open`/`read`/`write`/`close` seam needs
    only the durable session identity; behavior tests substitute the seam
    with fixture resources, so the layer must not demand the concrete
    `MCPSessionResource`.
    """

    @property
    def session_id(self) -> MCPSessionId: ...


def _require_mcp_session_resource(
    session: MCPSessionIdentity, *, context: str
) -> MCPSessionResource:
    """Narrow a session resource to the stdio-backed implementation.

    The concrete resource owns the transport-independent queue and session
    lifecycle; the seam above it stays structural so tests can substitute
    fixture resources.
    """
    if not isinstance(session, MCPSessionResource):
        raise TypeError(
            f"{context}: expected MCPSessionResource, got "
            f"resource_type={getattr(session, 'resource_type', None)!r}"
        )
    return session


class MCPSessionResource(FDResource):
    """One open MCP server connection, held in the driver _sessions registry."""

    resource_type = "mcp"

    def __init__(
        self,
        queue: asyncio.Queue[_MCPRequest],
        worker_task: asyncio.Task[None],
        session_id: MCPSessionId,
        config: ExternalToolRuntimeConfig,
        shared_resource_identity: str = "",
        on_close: Callable[[MCPSessionId], Awaitable[None]] | None = None,
        *,
        queue_config: IngressQueueConfig,
        credentials: SessionCredentials | None = None,
    ) -> None:
        self.credentials = credentials or SessionCredentials()
        self._queue = queue
        self._worker_task = worker_task
        self._session_id = session_id
        self.configuration = config
        self.shared_resource_identity = shared_resource_identity
        self._on_close = on_close
        self._closed = False
        self._pending_calls: dict[str, asyncio.Future[Any]] = {}
        self._queue_config = queue_config

    @property
    def server_name(self) -> str:
        return self.configuration.name

    def is_serving(self) -> bool:
        """Whether this session is open and its worker is still running."""

        return not self._closed and not self._worker_task.done()

    def raise_background_refusal(self) -> None:
        """Re-raise the permission refusal that ended this session's worker."""

        if self._worker_task.done() and not self._worker_task.cancelled():
            refusal = self._worker_task.exception()
            if isinstance(refusal, PermissionError):
                raise refusal

    @property
    def end_state(self) -> SessionState:
        """An intentional close is distinct from an unexpectedly stopped worker."""
        return SessionState.CLOSED if self._closed else SessionState.CRASHED

    @property
    def session_id(self) -> MCPSessionId:
        return self._session_id

    @classmethod
    async def open(
        cls,
        session_id: MCPSessionId,
        config: ExternalToolRuntimeConfig,
        shared_resource_identity: str = "",
        on_close: Callable[[MCPSessionId], Awaitable[None]] | None = None,
        *,
        queue_config: IngressQueueConfig,
        sessions: ExternalToolSessionOpener,
        host_cli_executor: HostCliExecutorPort | None = None,
        credentials: SessionCredentials | None = None,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> MCPSessionResource:
        credentials = credentials or SessionCredentials()
        queue: asyncio.Queue[_MCPRequest] = asyncio.Queue(maxsize=queue_config.maxsize)
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        worker_task = asyncio.create_task(
            _mcp_session_worker(
                config=config,
                queue=queue,
                ready=ready,
                host_cli_executor=host_cli_executor,
                sessions=sessions,
                credentials=credentials,
                authorize=authorize,
            ),
            name=f"mcp-session-{config.name}",
        )
        try:
            await asyncio.wait_for(
                asyncio.shield(ready),
                timeout=config.connect_timeout_ms / 1000,
            )
        except BaseException:
            # `BaseException`, not `Exception`: a connect the per-syscall guard
            # stops mid-handshake arrives as cancellation, and cancelling this
            # coroutine stops nothing the worker started -- the server process
            # would keep running with nobody holding it. Acquisition is
            # all-or-nothing, so the one exit that does not return a session
            # releases the worker whatever ended it.
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
            raise
        return cls(
            queue,
            worker_task,
            session_id,
            config,
            shared_resource_identity,
            on_close=on_close,
            queue_config=queue_config,
            credentials=credentials,
        )

    async def list_tools(
        self, *, authorize: Callable[[], Awaitable[None]] | None = None
    ) -> list[dict[str, Any]]:
        result = await self._request(
            _MCPRequestOperation.LIST,
            {},
            deadline=_list_deadline(),
            authorize=authorize,
        )
        if not isinstance(result, list):
            raise RuntimeError(
                f"MCP session {self.server_name!r} list_tools returned "
                f"{type(result).__name__}, expected list"
            )
        tools: list[dict[str, Any]] = []
        for index, item in enumerate(result):
            if not isinstance(item, dict):
                raise RuntimeError(
                    f"MCP session {self.server_name!r} list_tools item {index} returned "
                    f"{type(item).__name__}, expected dict"
                )
            tools.append({str(key): value for key, value in item.items()})
        return tools

    async def start_tool_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        ctx: StepKernelCtx,
        *,
        private_root: Path,
        deadline: LocalDeadline,
        authorize: Callable[[], Awaitable[None]] | None = None,
        dispatch: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        if self._closed:
            raise MCPSessionClosed(f"MCP session {self.server_name!r} is closed")
        if self._worker_task.done():
            if self._worker_task.cancelled():
                raise MCPSessionNotRunning(
                    f"MCP session {self.server_name!r} was cancelled"
                )
            self.raise_background_refusal()
            exc = self._worker_task.exception()
            raise MCPSessionNotRunning(
                f"MCP session {self.server_name!r} is not running"
            ) from exc
        if authorize is not None:
            await authorize()
        call_id = uuid.uuid4().hex
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending_calls[call_id] = future
        await enqueue_with_policy(
            self._queue,
            _MCPRequest(
                _MCPRequestOperation.CALL,
                {
                    "tool_name": tool_name,
                    "arguments": arguments,
                    "call_id": call_id,
                    "private_root": private_root,
                },
                future,
                deadline,
                authorize,
                None if dispatch is None else partial(dispatch, call_id),
            ),
            policy=self._queue_config.backpressure_policy,
            adapter=f"mcp:{self.server_name}",
        )
        return call_id

    def tool_call_future(self, call_id: str) -> asyncio.Future[Any]:
        future = self._pending_calls.get(call_id)
        if future is None:
            raise MCPCallNotFound(
                f"MCP session {self.server_name!r} has no pending call {call_id!r}"
            )
        return future

    async def _request(
        self,
        op: _MCPRequestOperation,
        payload: dict[str, Any],
        *,
        deadline: LocalDeadline,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> object:
        if self._closed:
            raise MCPSessionClosed(f"MCP session {self.server_name!r} is closed")
        if self._worker_task.done():
            if self._worker_task.cancelled():
                raise MCPSessionNotRunning(
                    f"MCP session {self.server_name!r} was cancelled"
                )
            self.raise_background_refusal()
            exc = self._worker_task.exception()
            raise MCPSessionNotRunning(
                f"MCP session {self.server_name!r} is not running"
            ) from exc
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        await enqueue_with_policy(
            self._queue,
            _MCPRequest(op, payload, future, deadline, authorize),
            policy=self._queue_config.backpressure_policy,
            adapter=f"mcp:{self.server_name}",
        )
        return await future

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close_future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        try:
            if not self._worker_task.done():
                # `close` always blocks regardless of the configured
                # backpressure policy: shedding a close request would orphan
                # the worker task and its subprocess, defeating cleanup.
                await self._queue.put(
                    _MCPRequest(
                        _MCPRequestOperation.CLOSE,
                        {},
                        close_future,
                        LocalDeadline.idle_only(),
                    )
                )
                await asyncio.shield(close_future)
            await asyncio.shield(self._worker_task)
        except PermissionError:
            logger.debug(f"[mcp] session ended by revocation name={self.server_name!r}")
        except Exception as exc:
            logger.warning(
                self.credentials.mask.text(
                    f"[mcp] session close error name={self.server_name!r}: {type(exc).__name__}: {exc}"
                )
            )
        on_close = self._on_close
        self._on_close = None
        if on_close is not None:
            await on_close(self._session_id)
        logger.debug(f"[mcp] session closed name={self.server_name!r}")


class MCPConnectRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=1)
    session_id: MCPSessionId | None = None


class MCPSessionRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server_name: str = Field(min_length=1)
    session_id: MCPSessionId


class MCPCallRequest(MCPSessionRequest):
    tool: str = Field(min_length=1)
    arguments: JsonObject


class MCPMetadataRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PreparedMCPConnection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server: MCPServerConfig | McpPackageServer | CodexAppPackageServer
    credentials: tuple[McpCredentialBinding, ...] = ()
    target: McpServerPermissionObject
    endpoint: PreparedMcpHttpEndpoint | None = None
    secret_requirements: tuple[PermissionRequirement, ...] = ()
    session_id: MCPSessionId | None = None


class PreparedMCPSession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    server_name: str = Field(min_length=1)
    session_id: MCPSessionId
    target: McpServerPermissionObject
    connection: PreparedMCPConnection | None = None
    acquisition: PreparedMCPConnection | None = None


class PreparedMCPCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session: PreparedMCPSession
    tool: str = Field(min_length=1)
    arguments: JsonObject


class PreparedMCPMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    descriptors: tuple[MCPServerDescriptor, ...]


class MCPDriver(ResourceDriver):
    resource_type = "mcp"

    def __init__(
        self,
        *,
        implementations: PluginImplementationResolver,
        queue_config: IngressQueueConfig = _DEFAULT_QUEUE_CONFIG,
        host_cli_executor: HostCliExecutorPort | None = None,
        sign_in: McpSignIn | None = None,
    ) -> None:
        self._implementations = implementations
        self._sessions: dict[MCPSessionId, MCPSessionResource] = {}
        self._sessions_lock = asyncio.Lock()
        self._session_owners: dict[MCPSessionId, ContextId] = {}
        self._session_targets: dict[MCPSessionId, McpServerPermissionObject] = {}
        self._session_acquisitions: dict[MCPSessionId, PreparedMCPConnection] = {}
        self._queue_config = queue_config
        self._host_cli_executor = host_cli_executor
        self._sign_in = sign_in
        self._renewals: set[asyncio.Task[str | None]] = set()
        self._completions = HandleCompletionTasks()

    async def _run_secret_bindings(
        self, ctx: StepKernelCtx
    ) -> SecretBindingMetadataReader:
        service = await ctx.resolve_runtime_config("tool-mcp")
        if not isinstance(service, RuntimeConfigSecretBindingMetadataPort):
            raise TypeError("MCP preparation requires canonical binding metadata")
        return NamedSecretBindings(service.read_secret_bindings())

    @staticmethod
    async def _materialize_bindings(
        requirements: tuple[PermissionRequirement, ...], ctx: StepKernelCtx
    ) -> SecretResolverPort | None:
        if not requirements:
            return None
        bindings: dict[str, SecretBindingMetadata] = {}
        for requirement in requirements:
            target = requirement.object
            if not isinstance(target, SecretBindingPermissionObject):
                raise TypeError("MCP credential target is not an opaque binding")
            binding = SecretBindingMetadata(
                name=target.name,
                owner=target.owner,
                binding_identity=target.binding_identity,
            )
            previous = bindings.get(str(binding.name))
            if previous is not None and previous != binding:
                raise PermissionError(
                    "MCP credential name selects conflicting lifetimes"
                )
            bindings[str(binding.name)] = binding
        return await require_run_owned_operations(ctx).materialize_secrets(
            SecretMaterializationRequest(bindings=tuple(bindings.values()))
        )

    def _find_authorized_session_id(
        self,
        *,
        context_id: str,
        server_name: str,
    ) -> MCPSessionId | None:
        if not server_name:
            return None
        for session_id, resource in self._sessions.items():
            if self._session_owners.get(session_id) != context_id:
                continue
            if resource.server_name != server_name or resource.credentials.ended:
                continue
            if session_id:
                return session_id
        return None

    def mcp_session_is_owned(
        self,
        *,
        context_id: str,
        session_id: str,
        server_name: str | None = None,
    ) -> bool:
        if not session_id:
            return False
        exact_session_id = MCPSessionId(session_id)
        resource = self._sessions.get(exact_session_id)
        return (
            resource is not None
            and self._session_owners.get(exact_session_id) == context_id
            and (
                server_name is None
                or (resource.is_serving() and resource.server_name == server_name)
            )
        )

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "mcp.list_configured",
                cls.mcp_list_configured,
                prepare=KernelPreparationBinding(
                    cls.prepare_list_configured, owner_type=cls
                ),
                module=MCP_TOOL_MODULE,
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                "mcp.connect",
                cls.mcp_connect,
                prepare=KernelPreparationBinding(cls.prepare_connect, owner_type=cls),
                module=MCP_TOOL_MODULE,
                ceiling=SyscallCeiling.STEP,
            ),
            kernel_op(
                "mcp.list",
                cls.mcp_list,
                prepare=KernelPreparationBinding(cls.prepare_list, owner_type=cls),
                module=MCP_TOOL_MODULE,
                ceiling=_MCP_LIST_CEILING,
            ),
            kernel_op(
                "mcp.call",
                cls.mcp_call,
                prepare=KernelPreparationBinding(cls.prepare_call, owner_type=cls),
                module=MCP_TOOL_MODULE,
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                "mcp.close",
                cls.mcp_close,
                prepare=KernelPreparationBinding(cls.prepare_close, owner_type=cls),
                module=MCP_TOOL_MODULE,
            ),
            kernel_op(
                ContextHostOperation.REGISTER_MCP_SERVER.value,
                cls.prepare_register,
                prepare=KernelPreparationBinding(cls.prepare_register, owner_type=cls),
                module=MCP_TOOL_MODULE,
                ceiling=SyscallCeiling.LOCAL,
            ),
        )

    async def prepare_register(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        native = require_context_operations(ctx)
        return await native.context_operations.prepare(
            ContextHostOperation.REGISTER_MCP_SERVER,
            ContextRegisterMcpServerRequest.model_validate(arguments),
            ctx=ctx,
        )

    @staticmethod
    def _ownership(
        requirements: tuple[PermissionRequirement, ...], ctx: StepKernelCtx
    ) -> tuple[PermissionRequirement, ...]:
        """The credential reads this Context owns by default; explicit none wins.

        Projected from the exact frozen requirements at every check, so a held
        session derives it again from its connect-time acquisition proof.
        """
        return owned_secret_requirements(requirements, context_id=ctx.context_id)

    @staticmethod
    def _credential_requirements(
        intent: PreparedMCPConnection,
    ) -> tuple[PermissionRequirement, ...]:
        return (
            *intent.secret_requirements,
            *(() if intent.endpoint is None else intent.endpoint.requirements),
        )

    @staticmethod
    def _connection_requirements(
        intent: PreparedMCPConnection,
    ) -> tuple[PermissionRequirement, ...]:
        return (
            PermissionRequirement(
                object=intent.target, level=PermissionLevel.READ_WRITE
            ),
            *MCPDriver._credential_requirements(intent),
        )

    @staticmethod
    def _acquisition(intent: PreparedMCPConnection) -> PreparedMCPConnection:
        # The requested handle selects an acquisition; it is not part of the
        # server configuration or credential lifetime that acquisition proved.
        return intent.model_copy(update={"session_id": None}, deep=True)

    async def _prepare_connection_intent(
        self, request: MCPConnectRequest, ctx: StepKernelCtx
    ) -> PreparedMCPConnection:
        connections = await self._configured_connections(ctx)
        matches = tuple(
            item for item in connections if item.target.name == request.connect_id
        )
        if not matches and _registered_url(ctx, request.connect_id) is not None:
            raise MCPServerRegisteredForNextExecution(request.connect_id)
        if len(matches) != 1:
            raise ValueError("MCP connection requires one exact configured server")
        return matches[0].model_copy(
            update={"session_id": request.session_id}, deep=True
        )

    async def _configured_connections(
        self, ctx: StepKernelCtx
    ) -> tuple[PreparedMCPConnection, ...]:
        requirement = self._metadata_requirement(ctx)
        await ctx.require_permissions((requirement,), ownership=(requirement,))
        service = await self.require_configured_metadata_authority(ctx)
        settings = read_mcp_runtime_settings(service)
        packages = await ctx.resolve_package_mcp_servers()
        resolver = await self._run_secret_bindings(ctx)
        credentials = {binding.connect_id: binding for binding in settings.credentials}
        if len(credentials) != len(settings.credentials):
            raise ValueError("MCP credentials require unique server identities")
        # An Instance credential also reaches Contexts that did not enable its
        # package; there it names no server and is not used.
        prepared: list[PreparedMCPConnection] = []
        names: set[str] = set()
        for server in (*settings.servers, *packages):
            name = (
                server.name
                if isinstance(server, MCPServerConfig)
                else server.connect_id
            )
            if name in names:
                raise ValueError("MCP configuration repeats a server identity")
            names.add(name)
            binding = credentials.get(name)
            if isinstance(server, MCPServerConfig):
                sources = tuple(
                    source
                    for source in service.read_plugin_config_value_sources()
                    if source.field_name == "servers" and source.entry_key == name
                )
                if len(sources) != 1:
                    raise ValueError("MCP server requires one exact declaring owner")
                source = sources[0]
                if (
                    source.owner_kind is OwnerScopeKind.CONTEXT
                    and source.context_origin is not None
                ):
                    owner = IMProfileOwner.context(source.context_origin.context_id)
                elif (
                    source.owner_kind is OwnerScopeKind.INSTANCE
                    and source.context_origin is None
                ):
                    owner = IMProfileOwner.instance()
                else:
                    raise ValueError("MCP server has no exact declaring provenance")
            else:
                owner = server.owner
            endpoint: PreparedMcpHttpEndpoint | None = None
            secret_source: object = {}
            if isinstance(server, CodexAppPackageServer):
                identity = json.dumps(
                    {"transport": "codex-app", "app_id": server.declaration.app_id},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            else:
                declaration = (
                    server
                    if isinstance(server, MCPServerConfig)
                    else server.declaration
                )
                if isinstance(server, MCPServerConfig):
                    secret_source = {
                        "env": {
                            key: value.model_dump(mode="json")
                            for key, value in server.env.items()
                        },
                        "headers": {
                            key: value.model_dump(mode="json")
                            for key, value in server.headers.items()
                        },
                    }
                elif binding is not None:
                    secret_source = {"env": binding.env, "headers": binding.headers}
                if declaration.transport is McpTransport.STDIO:
                    identity = prepare_mcp_stdio_endpoint(declaration)
                else:
                    if declaration.url is None:
                        raise ValueError("MCP HTTP server has no endpoint")
                    endpoint = prepare_mcp_http_endpoint(
                        declaration.url,
                        query_credentials=server.query_credentials
                        if isinstance(server, MCPServerConfig)
                        else None
                        if binding is None
                        else binding.query_credentials,
                        userinfo=server.userinfo
                        if isinstance(server, MCPServerConfig)
                        else None
                        if binding is None
                        else binding.userinfo,
                        instance_id=ctx.instance_id,
                        resolver=resolver,
                    )
                    identity = endpoint.identity
                    if isinstance(server, MCPServerConfig):
                        server = server.model_copy(
                            update={"url": endpoint.public_base_url}, deep=True
                        )
                    else:
                        server = server.model_copy(
                            update={
                                "declaration": server.declaration.model_copy(
                                    update={"url": endpoint.public_base_url}, deep=True
                                )
                            },
                            deep=True,
                        )
            secret_requirements: tuple[PermissionRequirement, ...] = ()
            if contains_secret_reference(secret_source):
                if resolver is None:
                    raise ValueError("MCP credential has no owner-scoped resolver")
                secret_requirements = secret_reference_requirements(
                    secret_source, instance_id=ctx.instance_id, resolver=resolver
                )
            prepared.append(
                PreparedMCPConnection(
                    server=server.model_copy(deep=True),
                    credentials=()
                    if binding is None
                    else (binding.model_copy(deep=True),),
                    target=McpServerPermissionObject(
                        instance_id=ctx.instance_id,
                        owner=owner,
                        name=name,
                        endpoint_identity=identity,
                    ),
                    endpoint=endpoint,
                    secret_requirements=secret_requirements,
                )
            )
        return tuple(prepared)

    async def prepare_connect(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = MCPConnectRequest.model_validate(arguments)
        intent = await self._prepare_connection_intent(request, ctx)
        requirements = self._connection_requirements(intent)
        return PreparedEffect(
            provider_input=intent,
            _execute=self.mcp_connect,
            requirements=requirements,
            ownership=self._ownership(requirements, ctx),
        )

    async def prepare_list(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        intent = await self._prepare_session(
            MCPSessionRequest.model_validate(arguments), ctx
        )
        requirements = self._session_requirements(intent, PermissionLevel.READ)
        return PreparedEffect(
            provider_input=intent,
            _execute=self.mcp_list,
            requirements=requirements,
            ownership=self._ownership(requirements, ctx),
        )

    async def prepare_call(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = MCPCallRequest.model_validate(arguments)
        session = await self._prepare_session(
            MCPSessionRequest(
                server_name=request.server_name, session_id=request.session_id
            ),
            ctx,
        )
        requirements = self._session_requirements(session, PermissionLevel.READ_WRITE)
        return PreparedEffect(
            provider_input=PreparedMCPCall(
                session=session,
                tool=request.tool,
                arguments=request.arguments,
            ),
            _execute=self.mcp_call,
            requirements=requirements,
            ownership=self._ownership(requirements, ctx),
        )

    async def prepare_close(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = MCPSessionRequest.model_validate(arguments)
        if not self.mcp_session_is_owned(
            context_id=ctx.context_id, session_id=request.session_id
        ):
            raise RuntimeError("MCP close requires this Context's held session")
        if self._sessions[request.session_id].server_name != request.server_name:
            raise RuntimeError("MCP close names a different server")
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind="mcp_session",
                resource_identity=str(request.session_id),
            ),
            level=PermissionLevel.READ_WRITE,
        )
        return PreparedEffect(
            provider_input=request,
            _execute=self.mcp_close,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    @staticmethod
    def _session_requirements(
        intent: PreparedMCPSession, level: PermissionLevel
    ) -> tuple[PermissionRequirement, ...]:
        if intent.connection is not None:
            return MCPDriver._connection_requirements(intent.connection)
        acquisition = intent.acquisition
        if acquisition is None:
            raise PermissionError("Held MCP session has no frozen acquisition proof")
        return (
            PermissionRequirement(object=intent.target, level=level),
            *MCPDriver._credential_requirements(acquisition),
        )

    async def _prepare_session(
        self, request: MCPSessionRequest, ctx: StepKernelCtx
    ) -> PreparedMCPSession:
        resource = self._grant_session(request.session_id, ctx)
        if resource.server_name != request.server_name:
            raise RuntimeError("MCP session names a different server")
        target = self._session_targets.get(request.session_id)
        if target is None:
            raise RuntimeError("Held MCP session has no admitted canonical target")
        acquisition = self._session_acquisitions.get(request.session_id)
        if acquisition is None or acquisition.target != target:
            raise PermissionError(
                "Held MCP session lost its canonical acquisition proof"
            )
        intent = PreparedMCPSession(
            server_name=request.server_name,
            session_id=request.session_id,
            target=target,
            acquisition=acquisition.model_copy(deep=True),
        )
        self._held_prepared_resource(intent, ctx)
        return intent

    async def _prepared_resource(
        self, intent: PreparedMCPSession, ctx: StepKernelCtx
    ) -> MCPSessionResource:
        if intent.connection is not None:
            return await self._open_prepared(
                intent.connection,
                ctx,
                await self._grant_connection(intent.connection, ctx),
            )
        return self._held_prepared_resource(intent, ctx)

    def _held_prepared_resource(
        self, intent: PreparedMCPSession, ctx: StepKernelCtx
    ) -> MCPSessionResource:
        resource = self._grant_session(intent.session_id, ctx)
        if (
            self._session_targets.get(intent.session_id) != intent.target
            or intent.acquisition is None
            or self._session_acquisitions.get(intent.session_id) != intent.acquisition
            or resource.server_name != intent.server_name
        ):
            raise MCPSessionClosed("The prepared MCP session is no longer available")
        return resource

    def _grant_session(
        self, session_id: MCPSessionId, ctx: StepKernelCtx
    ) -> MCPSessionResource:
        """The one holder and liveness check of a held MCP session.

        A session no longer in the table is closed to everyone, so its absence
        reveals nothing; a live session another Context holds is out of scope.
        """
        live = self._sessions.get(session_id)
        caller = str(ctx.context_id)
        owner = self._session_owners.get(session_id)
        granted = grant_held_resource(
            caller,
            HeldObservation(
                owner_context_id=str(owner) if live is not None and owner else caller,
                resource=live,
                serving=live is not None and live.is_serving(),
            ),
        )
        if isinstance(granted, Failure):
            if granted.failure().kind is RefusalKind.RESOURCE_CLOSED:
                raise MCPSessionClosed(
                    "The MCP session is no longer available",
                    reason=live.end_state if live is not None else SessionState.CLOSED,
                )
            raise RuntimeError("MCP session belongs to another Context")
        resource = granted.unwrap().resource
        if not isinstance(resource, MCPSessionResource):
            raise TypeError("A held MCP session is an MCPSessionResource")
        return resource

    @staticmethod
    async def _require_current_authority(
        ctx: StepKernelCtx, requirements: tuple[PermissionRequirement, ...]
    ) -> None:
        """A queued effect may use its frozen targets only while still allowed."""
        decision = await ctx.live_permissions.resolve(
            requirements, ownership=MCPDriver._ownership(requirements, ctx)
        )
        if decision.denied:
            raise PermissionDeniedError(
                decision.denied,
                writable_roots_only=decision.writable_roots_only,
                refusal=decision.refusal,
            )
        if decision.missing:
            raise PermissionError("Prepared MCP authority was withdrawn before contact")

    def _session_authorizer(
        self,
        intent: PreparedMCPSession,
        resource: MCPSessionResource,
        ctx: StepKernelCtx,
        requirements: tuple[PermissionRequirement, ...],
    ) -> Callable[[], Awaitable[None]]:
        async def authorize() -> None:
            def require_resource() -> None:
                resource.raise_background_refusal()
                acquisition = intent.connection or intent.acquisition
                if acquisition is not None:
                    acquisition = self._acquisition(acquisition)
                self._grant_session(resource.session_id, ctx)
                if (
                    self._sessions.get(resource.session_id) is not resource
                    or self._session_targets.get(resource.session_id) != intent.target
                    or self._session_acquisitions.get(resource.session_id)
                    != acquisition
                ):
                    raise MCPSessionClosed(
                        "Prepared MCP session ownership changed before contact"
                    )

            require_resource()
            await self._require_current_authority(ctx, requirements)
            require_resource()

        return authorize

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    @staticmethod
    def _metadata_requirement(ctx: StepKernelCtx) -> PermissionRequirement:
        return PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=ctx.context_id
            ),
            level=PermissionLevel.READ,
        )

    async def prepare_list_configured(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        MCPMetadataRequest.model_validate(arguments)
        requirement = self._metadata_requirement(ctx)
        await ctx.require_permissions((requirement,), ownership=(requirement,))
        service = await self.require_configured_metadata_authority(ctx)
        settings = read_mcp_runtime_settings(service)
        packages = await ctx.resolve_package_mcp_servers()
        bindings = {binding.connect_id: binding for binding in settings.credentials}
        resolver = await self._run_secret_bindings(ctx)
        descriptors: list[MCPServerDescriptor] = []
        names: set[str] = set()
        for server in (*settings.servers, *packages):
            name = (
                server.name
                if isinstance(server, MCPServerConfig)
                else server.connect_id
            )
            if name in names:
                raise ValueError("MCP configuration repeats a server identity")
            names.add(name)
            package = server if not isinstance(server, MCPServerConfig) else None
            if isinstance(server, MCPServerConfig):
                sources = tuple(
                    source
                    for source in service.read_plugin_config_value_sources()
                    if source.field_name == "servers" and source.entry_key == name
                )
                if len(sources) != 1:
                    raise ValueError("MCP metadata requires one declaring scope")
                scope = sources[0].owner_kind
            else:
                scope = server.owner.scope
            descriptors.append(
                MCPServerDescriptor(
                    connect_id=name,
                    description=server.description
                    if isinstance(server, MCPServerConfig)
                    else server.declaration.description
                    if isinstance(server, McpPackageServer)
                    else "",
                    origin=MCPServerOrigin.OWNERLESS
                    if package is None
                    else MCPServerOrigin.PACKAGE,
                    plugin_name=None if package is None else package.plugin_name,
                    scope=scope,
                    status=mcp_declared_server_status(
                        server, bindings.get(name), resolver=resolver
                    ),
                )
            )
        return PreparedEffect(
            provider_input=PreparedMCPMetadata(descriptors=tuple(descriptors)),
            _execute=self.mcp_list_configured,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def mcp_list_configured(
        self, intent: PreparedMCPMetadata, ctx: StepKernelCtx
    ) -> JsonValue:
        return [descriptor.model_dump(mode="json") for descriptor in intent.descriptors]

    @staticmethod
    def _verify_bindings(
        requirements: tuple[PermissionRequirement, ...],
        resolver: SecretResolverPort | None,
    ) -> None:
        for requirement in requirements:
            binding = requirement.object
            if not isinstance(binding, SecretBindingPermissionObject):
                raise TypeError(
                    "MCP prepared credential target is not a secret binding"
                )
            if (
                resolver is None
                or secret_binding_object(
                    binding.instance_id, resolver.binding_metadata(str(binding.name))
                )
                != binding
            ):
                raise PermissionError(
                    "MCP credential binding changed after preparation"
                )

    @staticmethod
    def _resolve_frozen_server(
        intent: PreparedMCPConnection, resolver: SecretResolverPort | None
    ) -> ResolvedMCPTransport:
        MCPDriver._verify_bindings(intent.secret_requirements, resolver)
        return resolve_prepared_mcp_runtime_server(
            intent.server,
            intent.credentials,
            endpoint=intent.endpoint,
            secret_resolver=resolver,
        )

    async def require_configured_metadata_authority(
        self,
        ctx: StepKernelCtx,
    ) -> ScopedToolRuntimeConfigServicePort:
        runtime_config = await ctx.resolve_runtime_config("tool-mcp")
        if not isinstance(runtime_config, ScopedToolRuntimeConfigServicePort):
            raise TypeError(
                "mcp.list_configured requires scoped runtime configuration; "
                f"service={type(runtime_config).__qualname__!r}"
            )
        return runtime_config

    async def mcp_connect(
        self, intent: PreparedMCPConnection, ctx: StepKernelCtx
    ) -> JsonObject:
        resource = await self._open_prepared(
            intent, ctx, await self._grant_connection(intent, ctx)
        )
        return {"session_id": str(resource.session_id)}

    async def open(self, args: dict[str, Any], ctx: StepKernelCtx) -> FDResource:
        """Restore through the same prepared object requirements as connect."""
        intent = await self._prepare_connection_intent(
            MCPConnectRequest.model_validate(args), ctx
        )
        return await self._open_prepared(
            intent, ctx, await self._grant_connection(intent, ctx)
        )

    async def _grant_connection(
        self, intent: PreparedMCPConnection, ctx: StepKernelCtx
    ) -> GrantedObject:
        """The one grant of a connection's server object, at its boundary."""
        return await self._admitted_or_granted(
            self._connection_requirements(intent), ctx
        )

    async def _admitted_or_granted(
        self, requirements: tuple[PermissionRequirement, ...], ctx: StepKernelCtx
    ) -> GrantedObject:
        """The admission's own grant, or a new boundary when none covers these."""
        held = admitted_object(requirements)
        if held is not None:
            return held
        return await ctx.require_permissions(
            requirements, ownership=self._ownership(requirements, ctx)
        )

    async def _open_prepared(
        self,
        intent: PreparedMCPConnection,
        ctx: StepKernelCtx,
        granted: GrantedObject,
    ) -> MCPSessionResource:
        requirements = self._connection_requirements(intent)
        granted.require_covers(requirements)
        requested_session_id = intent.session_id
        connect_id = intent.target.name
        resolved_transport = self._resolve_frozen_server(
            intent,
            await self._materialize_bindings(
                self._credential_requirements(intent), ctx
            ),
        )
        materialized = materialize_mcp_runtime_server(resolved_transport.configuration)
        if isinstance(materialized, MCPRuntimeServerConfig):
            if materialized.credential_unbound:
                raise McpOAuthAuthorizationRequired(connect_id)
            McpOAuthTransportAuthorization.require_bearer_header(
                connect_id=connect_id,
                transport=materialized.transport,
                headers=materialized.headers,
                credential_required=materialized.credential_required,
            )
            if materialized.data_root is not None:
                make_directories(materialized.data_root)
        async with self._sessions_lock:
            await ctx.require_permissions(
                requirements, ownership=self._ownership(requirements, ctx)
            )
            if (
                requested_session_id is not None
                and requested_session_id in self._sessions
            ):
                owner = self._session_owners.get(requested_session_id)
                if owner != ctx.context_id:
                    raise OperationRefused(
                        "mcp: that session belongs to another Context, so this "
                        "Context cannot open it.",
                        details={
                            "session_id": requested_session_id,
                            "owner": None if owner is None else str(owner),
                            "context_id": str(ctx.context_id),
                        },
                    )
                live_resource = self._sessions[requested_session_id]
                if live_resource.server_name != connect_id:
                    raise OperationRefused(
                        "mcp: that session is connected to a different server "
                        "than the one asked for.",
                        details={
                            "session_id": requested_session_id,
                            "expected": live_resource.server_name,
                            "got": connect_id,
                        },
                    )
                if (
                    self._session_targets.get(requested_session_id) != intent.target
                    or self._session_acquisitions.get(requested_session_id)
                    != self._acquisition(intent)
                    or live_resource.configuration != materialized
                ):
                    raise ValueError(
                        "MCP live session configuration changed; close it before reconnecting"
                    )
                return live_resource
            session_id = requested_session_id or self._find_authorized_session_id(
                context_id=str(ctx.context_id), server_name=connect_id
            )
            session_id = session_id or MCPSessionId(uuid.uuid4().hex)
            if session_id in self._sessions:
                logger.debug(
                    "[mcp] reconnecting to existing session "
                    f"name={connect_id!r} session_id={session_id!r}"
                )
                existing = self._sessions[session_id]
                if (
                    self._session_targets.get(session_id) != intent.target
                    or self._session_acquisitions.get(session_id)
                    != self._acquisition(intent)
                    or existing.configuration != materialized
                ):
                    raise ValueError(
                        "MCP live session configuration changed; close it before reconnecting"
                    )
                return existing

            async def authorize_connection() -> None:
                await self._require_current_authority(ctx, requirements)

            new_resource = await MCPSessionResource.open(
                session_id,
                materialized,
                on_close=self._remove_session,
                queue_config=self._queue_config,
                sessions=self._implementations.resolve(EXTERNAL_TOOL_SESSIONS),
                host_cli_executor=self._host_cli_executor,
                credentials=self._session_credentials(
                    intent, resolved_transport, ctx.context_id
                ),
                authorize=authorize_connection,
            )
            self._sessions[session_id] = new_resource
            self._session_owners[session_id] = ctx.context_id
            self._session_targets[session_id] = intent.target
            self._session_acquisitions[session_id] = self._acquisition(intent)
            return new_resource

    def _session_credentials(
        self,
        intent: PreparedMCPConnection,
        transport: ResolvedMCPTransport,
        context_id: ContextId,
    ) -> SessionCredentials:
        config = transport.configuration
        token = (
            bearer_token(config.headers)
            if isinstance(config, MCPRuntimeServerConfig) and _is_remote_mcp(config)
            else None
        )
        names = frozenset(
            str(requirement.object.name)
            for requirement in intent.secret_requirements
            if isinstance(requirement.object, SecretBindingPermissionObject)
        )
        sign_in = self._sign_in
        if sign_in is None or token is None or not names:
            return SessionCredentials(
                transport.credentials, transport.derived_credentials
            )

        async def renew(sent: str, refused: bool) -> str | None:
            # A server may accept a refresh token once: what it returns must be
            # stored even when the call that asked for it is cancelled.
            renewal = asyncio.create_task(
                sign_in.renewed(
                    connect_id=intent.target.name,
                    context_id=context_id,
                    secret_names=names,
                    token=sent,
                    refused=refused,
                ),
                name="mcp-sign-in-renewal",
            )
            self._renewals.add(renewal)
            renewal.add_done_callback(self._renewals.discard)
            return await asyncio.shield(renewal)

        return SessionCredentials(
            transport.credentials,
            transport.derived_credentials,
            token=token,
            renew=renew,
        )

    async def _release_shared_session(
        self,
        *,
        context_id: str,
        session_id: MCPSessionId,
    ) -> None:
        if self._session_owners.get(session_id) != context_id:
            raise RuntimeError(
                "MCPDriver._release_shared_session: Task does not own session; "
                f"context_id={context_id!r}, session_id={session_id!r}"
            )
        resource = self._sessions.get(session_id)
        if resource is not None:
            await resource.close()

    held_handle_types: ClassVar[frozenset[str]] = frozenset({MCP_HANDLE_TYPE})

    def holds(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> bool:
        """Whether this driver holds a serving MCP session for *context_id*.

        Reads the session table and the worker task's own state; it sends
        nothing to the server.
        """
        session_id = MCPSessionId(str(identity.get("session_id") or ""))
        resource = self._sessions.get(session_id)
        owner = self._session_owners.get(session_id)
        if resource is None or owner is None or owner != context_id:
            return False
        return resource.is_serving()

    def recorded_end(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> SessionState | None:
        session_id = MCPSessionId(str(identity.get("session_id") or ""))
        if session_id not in self._sessions:
            return SessionState.CLOSED
        if self._session_owners.get(session_id) != context_id:
            return None
        return self._sessions[session_id].end_state

    def held_by(self, *, context_id: ContextId) -> tuple[HeldResource, ...]:
        """Every live session held by this Context, across executions."""

        return tuple(
            HeldResource(
                handle_type=MCP_HANDLE_TYPE,
                identity=(
                    ("server_name", resource.server_name),
                    ("session_id", str(session_id)),
                ),
            )
            for session_id, resource in sorted(self._sessions.items())
            if self._session_owners.get(session_id) == context_id
        )

    async def release_held(
        self, resource: HeldResource, *, context_id: ContextId
    ) -> None:
        """Close one session held by the same Context."""

        session_id = MCPSessionId(str(dict(resource.identity)["session_id"]))
        if self._session_owners.get(session_id) != context_id:
            return
        held = self._sessions.get(session_id)
        if held is not None:
            await held.close()

    async def _remove_session(self, session_id: MCPSessionId) -> None:
        async with self._sessions_lock:
            self._sessions.pop(session_id, None)
            self._session_owners.pop(session_id, None)
            self._session_targets.pop(session_id, None)
            self._session_acquisitions.pop(session_id, None)

    async def mcp_list(
        self, intent: PreparedMCPSession, ctx: StepKernelCtx
    ) -> JsonValue:
        requirements = self._session_requirements(intent, PermissionLevel.READ)
        await self._admitted_or_granted(requirements, ctx)
        resource = await self._prepared_resource(intent, ctx)
        authorize = self._session_authorizer(intent, resource, ctx, requirements)
        tools = validate_json_value(
            await self.read(resource, {}, ctx, authorize=authorize),
            location="mcp.list result",
        )
        return resource.credentials.mask.json(tools)

    async def mcp_call(self, intent: PreparedMCPCall, ctx: StepKernelCtx) -> JsonObject:
        requirements = self._session_requirements(
            intent.session, PermissionLevel.READ_WRITE
        )
        await self._admitted_or_granted(requirements, ctx)
        session_id = intent.session.session_id
        server_name = intent.session.server_name
        tool_name = intent.tool
        filled = filled_arguments()
        arguments = (
            intent.arguments
            if filled is None
            else validate_json_object_projection(
                filled["arguments"], location="mcp.call filled arguments"
            )
        )
        resource = await self._prepared_resource(intent.session, ctx)
        authorize = self._session_authorizer(
            intent.session, resource, ctx, requirements
        )
        filled_credentials = tuple(boundary_credentials())
        private_root = ctx.private_root
        deadline = LocalDeadline(
            asyncio.get_running_loop().time() + MCP_CALL_TIMEOUT_SECONDS
        )
        operations = require_run_owned_operations(ctx)
        # The call is queued behind the session worker. Its Operation stays
        # pre-effect until the worker takes it off the queue: a restart before
        # that point reads a call that was never sent, not an unknown outcome.
        recorded: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        sent = False

        async def dispatch(dispatched_call_id: str) -> None:
            nonlocal sent
            await recorded
            await operations.record_handle_operation_started(
                OperationId(f"handle:mcp:{ctx.context_id}:{dispatched_call_id}")
            )
            sent = True

        result = await self.write(
            resource,
            {
                "tool": tool_name,
                "arguments": arguments,
                "private_root": private_root,
                "deadline": deadline,
                "dispatch": dispatch,
            },
            ctx,
            authorize=authorize,
        )
        if not isinstance(result, dict):
            raise RuntimeError("MCPDriver.mcp_call: expected dict result")
        call_id = str(result.get("call_id") or "")
        operation_id = OperationId(f"handle:mcp:{ctx.context_id}:{call_id}")
        identity = McpCallIdentity(
            call_id=call_id,
            session_id=str(session_id),
            server_name=server_name,
            tool_name=tool_name,
        )
        try:
            await operations.submit_handle_operation(
                HandleOperationSubmission(
                    operation_id=operation_id,
                    identity=identity,
                    operation="mcp.call",
                    timeout_seconds=MCP_CALL_TIMEOUT_SECONDS,
                    defer_start=True,
                )
            )
        except BaseException as error:
            # Nothing was recorded, so the queued request must never be sent.
            recorded.set_exception(error)
            recorded.exception()
            raise
        recorded.set_result(None)
        live_resource = _require_mcp_session_resource(
            resource,
            context="MCPDriver.mcp_call",
        )
        owning_context_id = ContextId(str(ctx.context_id))
        self._completions.register_context_work(
            operation_id,
            run_id=ctx.run_id,
            context_id=owning_context_id,
            close=partial(
                self._cancel_live_call,
                live_resource.tool_call_future(call_id),
            ),
        )

        def mask() -> SecretMask:
            held = live_resource.credentials
            return secret_mask((*held.sent, *filled_credentials), derived=held.derived)

        live_resource.tool_call_future(call_id).add_done_callback(
            lambda future: self._schedule_call_completion(
                future,
                run_id=ctx.run_id,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                context_id=owning_context_id,
                mask=mask(),
                was_sent=lambda: sent,
                call=call_label(
                    tool_name,
                    mask().json(arguments),
                ),
            )
        )
        return {
            "call_id": call_id,
            "tool": tool_name,
            "operation_id": str(operation_id),
        }

    async def mcp_close(
        self, intent: MCPSessionRequest, ctx: StepKernelCtx
    ) -> JsonObject:
        session_id = intent.session_id
        if not self.mcp_session_is_owned(
            context_id=ctx.context_id, session_id=session_id
        ):
            raise RuntimeError(
                f"[MCPDriver] live session access denied: session_id={session_id!r}"
            )
        await self._release_shared_session(
            context_id=ctx.context_id, session_id=session_id
        )
        return {"ok": True, "closed": True, "session_id": session_id}

    @staticmethod
    async def _cancel_live_call(future: asyncio.Future[object]) -> None:
        """Stop one in-flight tool call.

        The pending call's future is the whole of it: cancelling it is what
        `mcp_call_cancel` already does, and the session's own dispatch stops
        waiting on a cancelled call.
        """

        if not future.done():
            future.cancel()

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        try:
            await self._completions.release_context(context_id)
        finally:
            for session_id, owner in tuple(self._session_owners.items()):
                if owner == context_id:
                    resource = self._sessions.get(session_id)
                    if resource is not None:
                        await resource.close()

    async def shutdown(self) -> None:
        await self._completions.shutdown()
        await asyncio.gather(*self._renewals, return_exceptions=True)
        for resource in tuple(self._sessions.values()):
            await resource.close()
        self._sessions.clear()
        self._session_owners.clear()

    def _schedule_call_completion(
        self,
        future: asyncio.Future[Any],
        *,
        run_id: RunId | None,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: McpCallIdentity,
        context_id: ContextId,
        mask: SecretMask,
        was_sent: Callable[[], bool] = lambda: True,
        call: str | None = None,
    ) -> None:
        self._completions.schedule(
            operation_id,
            lambda: self._complete_call_operation(
                future,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                mask=mask,
                was_sent=was_sent,
                call=call,
            ),
            run_id=run_id,
            context_id=context_id,
            settlement=CompletionSettlement(
                operations=operations, identity=identity, operation="mcp.call"
            ),
        )

    @staticmethod
    async def _complete_call_operation(
        future: asyncio.Future[Any],
        *,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: McpCallIdentity,
        mask: SecretMask,
        was_sent: Callable[[], bool] = lambda: True,
        call: str | None = None,
    ) -> None:
        label = call or call_label(identity.tool_name) or identity.tool_name
        try:
            result = await await_operation_outcome(future)
        except HandleOperationCancelled:
            error = SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code=SyscallErrorCode("mcp_call_cancelled"),
                developer=DeveloperDiagnostic(
                    summary=f"MCP call {identity.call_id!r} was cancelled"
                ),
                agent_sentence=call_outcome_sentence(
                    label,
                    CallOutcome.CANCELLED,
                    "it was cancelled after it was sent" if was_sent() else None,
                ),
                details={"call_id": identity.call_id},
            )
            status = OperationOutcome.CANCELLED
        except TimeoutError:
            error = SyscallError(
                category=SyscallErrorCategory.TIMEOUT,
                code=SyscallErrorCode("mcp_call_timed_out"),
                developer=DeveloperDiagnostic(
                    summary=f"MCP call {identity.call_id!r} ran out of time"
                ),
                agent_sentence=(
                    call_outcome_sentence(
                        label,
                        CallOutcome.OUTCOME_UNKNOWN,
                        "it ran out of time after it was sent",
                    )
                    if was_sent()
                    else call_outcome_sentence(
                        label, CallOutcome.NOT_STARTED, "it ran out of time"
                    )
                ),
                details={"call_id": identity.call_id},
            )
            status = OperationOutcome.TIMED_OUT
        except Exception as exception:
            safe_exception = _masked_mcp_exception(exception, mask)
            unknown = isinstance(exception, MCPSessionClosed) and was_sent()
            summary = mask.text(
                f"MCP call {identity.call_id!r} failed: "
                f"{type(exception).__name__}: {exception}"
            )
            details: JsonObject = {"exception_type": type(exception).__name__}
            if unknown:
                # The closed-session text says no call ran, but the request was
                # sent: the recorded outcome and the sentence agree.
                error = expected_syscall_error(
                    call_outcome_sentence(
                        label,
                        CallOutcome.OUTCOME_UNKNOWN,
                        "its session closed after it was sent and no result "
                        "was recorded",
                    ),
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("mcp_call_failed"),
                    summary=summary,
                    details=details,
                )
            else:
                error = build_syscall_error(
                    safe_exception,
                    category=SyscallErrorCategory.EXTERNAL,
                    code=SyscallErrorCode("mcp_call_failed"),
                    summary=summary,
                    agent_sentence=call_failure_sentence(
                        label, str(safe_exception), failure_clause(safe_exception)
                    ),
                    details=details,
                )
            status = (
                OperationOutcome.OUTCOME_UNKNOWN if unknown else OperationOutcome.FAILED
            )
        else:
            await operations.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation="mcp.call",
                    status=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value=_mask_mcp_call_result(result, mask)),
                )
            )
            return
        await operations.complete_handle_operation(
            HandleCompletionWithError(
                operation_id=operation_id,
                identity=identity,
                operation="mcp.call",
                status=status,
                error=error,
            )
        )

    async def read(
        self,
        session: MCPSessionIdentity,
        args: dict[str, Any],
        ctx: StepKernelCtx,
        *,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> list[dict[str, object]]:
        resource = _require_mcp_session_resource(session, context="MCPDriver.read")
        tools = await resource.list_tools(authorize=authorize)
        normalized: list[dict[str, object]] = []
        for tool in tools:
            if not str(tool.get("name", "") or ""):
                continue
            normalized.append(_project_listed_tool(tool))
        return normalized

    async def write(
        self,
        session: MCPSessionIdentity,
        args: dict[str, Any],
        ctx: StepKernelCtx,
        *,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> object:
        """Start one MCP tool call. This is the driver's only write mode.

        The terminal result is read back through the async Operation
        mechanism (``operation.result.read``, `mcp_call`), not through a
        second write mode: an unresolved call has no separate poll path here.
        """
        resource = _require_mcp_session_resource(session, context="MCPDriver.write")
        tool = _required_nonempty_str(args, "tool", context="MCPDriver.write")
        arguments: dict[str, Any] = args.get("arguments") or {}
        private_root = args.get("private_root")
        if not isinstance(private_root, Path):
            raise TypeError(
                "MCPDriver.write: call requires a private_root Path; "
                f"got {type(private_root).__name__}"
            )
        deadline = args.get("deadline")
        if not isinstance(deadline, LocalDeadline):
            raise TypeError(
                "MCPDriver.write: call requires a LocalDeadline; "
                f"got {type(deadline).__name__}"
            )
        try:
            call_id = await resource.start_tool_call(
                tool,
                arguments,
                ctx,
                private_root=private_root,
                deadline=deadline,
                authorize=authorize,
                dispatch=args.get("dispatch"),
            )
            return {"call_id": call_id}
        except Exception as exc:
            logger.warning(
                f"[mcp] tool call start failed name={resource.server_name!r} tool={tool!r}: {type(exc).__name__}: {exc}"
            )
            raise

    async def close(self, session: MCPSessionIdentity, ctx: StepKernelCtx) -> None:
        resource = _require_mcp_session_resource(session, context="MCPDriver.close")
        await self._release_shared_session(
            context_id=ctx.context_id, session_id=resource.session_id
        )
