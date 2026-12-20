"""Eager MCP activation inside the run's root Task's first Step.

Real activation happens here, inside a live Step, because
``MCPSessionResource.open`` requires a live ``StepKernelCtx`` that only
exists once a Step has started (``step.started`` is the durable activation
barrier; see ``docs/architecture/context-execution-model.md``). This module
reuses ``MCPDriver.mcp_connect``/``mcp_list`` unmodified, through the exact
kernel-op routing an Agent-issued ``mcp.connect()``/``MCPHandle.list()`` call
reaches. When that executor is bound to ``RecordedSandboxSyscallDispatcher``,
connect and list commit the canonical request and execution-started facts
before the driver runs, so admission sees the owned executing operation. The
driver's exception still propagates: a config-shape failure fails the Step,
and a live transport failure omits that server's Handle and names the server,
with its reason, in the first Step's opening brief. An executor with no recorder still
dispatches without a log. The resulting Handle becomes durable only by being
bound into the Task's namespace, exactly like a model-constructed one.
"""

from __future__ import annotations

from typing import Protocol

from loguru import logger
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOrigin,
    OperationOutcome,
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.mcp_oauth import McpOAuthAuthorizationRequired
from perdura.abi.plugin.mcp_tool_row import McpToolRow
from perdura.abi.plugin.runtime_settings import (
    MCPSettingsView,
    ToolRuntimeConfigServicePort,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.opening_bound_mcp import BoundMcpHandle, FailedMcpServer
from perdura.kernel.execution.runtime_context import StepRuntimeWorkItemBinding
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from perdura.primitive.text import clip_cell
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from pydantic import BaseModel, ConfigDict, ValidationError

_MCP_HANDLE_TYPE = "MCPHandle"
_TOOL_MCP_PLUGIN = "tool-mcp"


class EagerMcpKernelPort(Protocol):
    """The narrow subset of BoundVfsSyscallExecutor eager activation needs."""

    async def build_context(
        self,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> StepKernelCtx: ...

    async def dispatch_unrecorded(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
    ) -> SyscallResult: ...


class EagerMcpConfigShapeError(RuntimeError):
    """MCP-EAGER-004: a config-shape failure -- fails the Task's first Step.

    Raised only for the zero-I/O checks MCPDriver.open performs before it
    calls MCPSessionResource.open: an eager server's connect_id not
    resolving to exactly one configured server, or its required auth header
    being missing. The caller must let this fail the Step (and therefore the
    run), the same fail-fast bucket as an unknown eager Skill name.
    """


class EagerMcpActivation(BaseModel):
    """What eager activation bound, and which servers it could not reach."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bindings: tuple[StepRuntimeWorkItemBinding, ...] = ()
    failed: tuple[FailedMcpServer, ...] = ()


# The reason the Agent reads is one line of a brief subject.
_FAILURE_REASON_CHARS = 300


def _failure(server_name: str, error: Exception) -> FailedMcpServer:
    detail = " ".join(sanitize_diagnostic_text(str(error)).split())
    reason = f"{type(error).__name__}: {detail}" if detail else type(error).__name__
    return FailedMcpServer(
        server_name=server_name, reason=clip_cell(reason, _FAILURE_REASON_CHARS)
    )


def mcp_public_name(server_name: str) -> str:
    """Derive a valid, collision-resistant namespace variable name.

    ContextCreateSpec.mcp_servers names are operator-configured strings, not
    guaranteed Python identifiers; `mcp_` prefixing keeps the derived name
    visibly distinct from anything a model would choose itself.
    """
    sanitized = "".join(
        char if (char.isalnum() or char == "_") else "_" for char in server_name
    )
    if not sanitized or sanitized[0].isdigit():
        sanitized = f"_{sanitized}"
    return f"mcp_{sanitized}"


async def activate_eager_mcp_servers(
    kernel: EagerMcpKernelPort,
    *,
    context_id: ContextId,
    run_id: RunId,
    step_id: StepId,
    deadline: LocalDeadline,
) -> EagerMcpActivation:
    """Connect-then-list every ContextCreateSpec.mcp_servers-configured server, once.

    Returns one namespace-ready binding per server that reached a connected,
    tool-listed session. A server whose real transport open/handshake fails
    (MCP-EAGER-005) is returned as failed rather than raised: the Step still
    starts normally, its opening brief names the server and why, and that
    server stays reachable through the model's own mcp.connect() ->
    MCPHandle.list() path.
    """
    origin = StepOperationOrigin(step_id=step_id)
    config_ctx = await kernel.build_context(
        operation_id=OperationId(f"eager-mcp:{run_id}:config"),
        origin=origin,
        step_id=step_id,
        deadline=deadline,
    )
    runtime_config = await config_ctx.resolve_runtime_config(_TOOL_MCP_PLUGIN)
    # The same parse perdura.plugins.builtin.mcp.runtime_settings
    # .read_mcp_runtime_settings performs, inlined: perdura.infra may not import
    # perdura.plugins (the onion dependency direction this repository's own
    # architecture contract check enforces), and MCPSettingsView itself is
    # already an ABI-level model this module may depend on directly.
    settings = MCPSettingsView.model_validate(
        runtime_config.read_plugin_config_payload(_TOOL_MCP_PLUGIN)
    )
    if not settings.mcp_eager_activation or not settings.servers:
        return EagerMcpActivation()
    bindings: list[StepRuntimeWorkItemBinding] = []
    failed: list[FailedMcpServer] = []
    for server in settings.servers:
        binding = await _activate_one_server(
            kernel,
            server_name=server.name,
            context_id=context_id,
            run_id=run_id,
            step_id=step_id,
            origin=origin,
            deadline=deadline,
        )
        if isinstance(binding, FailedMcpServer):
            failed.append(binding)
        else:
            bindings.append(binding)
    return EagerMcpActivation(bindings=tuple(bindings), failed=tuple(failed))


async def _activate_one_server(
    kernel: EagerMcpKernelPort,
    *,
    server_name: str,
    context_id: ContextId,
    run_id: RunId,
    step_id: StepId,
    origin: OperationOrigin,
    deadline: LocalDeadline,
) -> StepRuntimeWorkItemBinding | FailedMcpServer:
    try:
        connect_result = await kernel.dispatch_unrecorded(
            SyscallRequest(
                name="mcp.connect",
                result_authority=MessageAuthority.RUNTIME,
                arguments={"connect_id": server_name},
            ),
            operation_id=OperationId(f"eager-mcp:{run_id}:{server_name}:connect"),
            origin=origin,
            step_id=step_id,
            deadline=deadline,
        )
    except (ValueError, McpOAuthAuthorizationRequired) as error:
        # MCP-EAGER-004: everything MCPDriver.open does before it calls
        # MCPSessionResource.open is a zero-I/O config-shape check against
        # already-resolved configuration, and raises exactly one of these
        # two types. Propagate so the Step (and therefore the run) fails.
        raise EagerMcpConfigShapeError(
            "eager_mcp_activation.py:_activate_one_server: config-shape "
            f"failure activating eager MCP server; server={server_name!r} "
            f"run_id={run_id!r} error={type(error).__name__}: {error}"
        ) from error
    except Exception as error:
        # MCP-EAGER-005: anything else can only come from
        # MCPSessionResource.open itself (the real transport open and
        # session.initialize() handshake) -- a live-I/O failure. The Step
        # starts without this Handle and its brief names the server.
        logger.warning(
            "[eager-mcp] connect failed; the opening brief names the server "
            f"context_id={context_id!r} run_id={run_id!r} server={server_name!r} "
            f"error={type(error).__name__}: {error}"
        )
        return _failure(server_name, error)
    connect_value = connect_result.value
    if not isinstance(connect_value, dict):
        raise RuntimeError(
            "eager_mcp_activation.py:_activate_one_server: mcp.connect "
            f"returned {type(connect_value).__name__}, expected dict; "
            f"server={server_name!r}"
        )
    session_id = connect_value.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        raise RuntimeError(
            "eager_mcp_activation.py:_activate_one_server: mcp.connect result "
            f"is missing session_id; server={server_name!r}"
        )
    try:
        list_result = await kernel.dispatch_unrecorded(
            SyscallRequest(
                name="mcp.list",
                result_authority=MessageAuthority.RUNTIME,
                arguments={"server_name": server_name, "session_id": session_id},
            ),
            operation_id=OperationId(f"eager-mcp:{run_id}:{server_name}:list"),
            origin=origin,
            step_id=step_id,
            deadline=deadline,
        )
    except Exception as error:
        # The session already opened successfully; a failure listing tools
        # from here on is a live-I/O failure exactly like the connect case.
        logger.warning(
            "[eager-mcp] list failed after connect; the opening brief names the server "
            f"context_id={context_id!r} run_id={run_id!r} server={server_name!r} "
            f"error={type(error).__name__}: {error}"
        )
        return _failure(server_name, error)
    tools = list_result.value
    if not isinstance(tools, list):
        raise RuntimeError(
            "eager_mcp_activation.py:_activate_one_server: mcp.list returned "
            f"{type(tools).__name__}, expected list; server={server_name!r}"
        )
    return StepRuntimeWorkItemBinding(
        public_name=mcp_public_name(server_name),
        handle_type=_MCP_HANDLE_TYPE,
        data={
            "server_name": server_name,
            "session_id": session_id,
            "mcp_tools": tools,
        },
    )


def mcp_servers_connected_ahead(
    runtime_config: ToolRuntimeConfigServicePort,
) -> dict[str, str]:
    """The configured MCP servers a Context's first code connects, by Handle name."""

    settings = MCPSettingsView.model_validate(
        runtime_config.read_plugin_config_payload(_TOOL_MCP_PLUGIN)
    )
    if not settings.mcp_eager_activation:
        return {}
    return {mcp_public_name(server.name): server.name for server in settings.servers}


def mcp_connected_ahead_lines(
    state: ContextState, servers: dict[str, str]
) -> tuple[str, ...]:
    """Each pre-connected Handle, its server and how its connection went.

    The first ``mcp.connect`` code made for a server is the one its first
    CodeRun made before its code ran.
    """

    lines: list[str] = []
    for public_name, server in servers.items():
        first = min(
            (
                operation
                for operation in state.operations.operations
                if isinstance(operation.origin, CodeRunOperationOrigin)
                and operation.request.name == "mcp.connect"
                and isinstance(arguments := operation.request.arguments, dict)
                and arguments.get("connect_id") == server
            ),
            key=lambda operation: operation.requested_at,
            default=None,
        )
        if first is None:
            status = "connects when this Agent's code first runs"
        elif first.outcome is None:
            status = "connecting"
        elif first.outcome is OperationOutcome.SUCCEEDED:
            status = "connected"
        else:
            cause = (
                first.error.agent_sentence
                if first.error is not None
                else first.outcome.value
            )
            status = (
                f"did not connect: {cause} "
                f"`{public_name} = await mcp.connect({server!r})` tries again"
            )
        lines.append(f"{public_name}: MCP server {server!r}, {status}")
    return tuple(lines)


def _tool_row(tool: object, server_name: str) -> McpToolRow:
    try:
        return McpToolRow.model_validate(tool)
    except ValidationError as error:
        raise ValueError(
            "eager_mcp_activation.py:bound_mcp_handles: a bound MCPHandle's "
            f"tool row is not the row mcp.list returns; server={server_name!r} "
            f"error={error}"
        ) from error


def bound_mcp_handles(
    bindings: tuple[StepRuntimeWorkItemBinding, ...],
) -> tuple[BoundMcpHandle, ...]:
    """The bound Handles and their `list()` rows, for the first Step's brief."""

    handles: list[BoundMcpHandle] = []
    for binding in bindings:
        data = binding.data
        if binding.handle_type != _MCP_HANDLE_TYPE or not isinstance(data, dict):
            continue
        server_name = str(data.get("server_name") or "")
        tools = data.get("mcp_tools")
        if not isinstance(tools, list):
            raise ValueError(
                "eager_mcp_activation.py:bound_mcp_handles: a bound MCPHandle "
                f"carries no list of tool rows; server={server_name!r} "
                f"mcp_tools={type(tools).__name__}"
            )
        handles.append(
            BoundMcpHandle(
                public_name=binding.public_name,
                server_name=server_name,
                rows=tuple(_tool_row(tool, server_name) for tool in tools),
            )
        )
    return tuple(handles)


__all__ = [
    "EagerMcpActivation",
    "EagerMcpConfigShapeError",
    "EagerMcpKernelPort",
    "activate_eager_mcp_servers",
    "bound_mcp_handles",
    "mcp_connected_ahead_lines",
    "mcp_public_name",
    "mcp_servers_connected_ahead",
]
