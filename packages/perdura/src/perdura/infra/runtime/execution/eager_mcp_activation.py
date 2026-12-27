"""Native MCP connected-ahead names and their observed status."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.syscall import (
    OperationOutcome,
)
from perdura.abi.plugin.runtime_settings import (
    MCPSettingsView,
    ToolRuntimeConfigServicePort,
)
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.execution.agent_prompt_sections import PromptEntry
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.primitive.text import clip_cell

_MCP_HANDLE_TYPE = "MCPHandle"
_TOOL_MCP_PLUGIN = "tool-mcp"
_AHEAD_DESCRIPTION_CHARS = 240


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
    rows: RowReader,
    servers: dict[str, str],
    descriptions: Mapping[str, str] | None = None,
) -> tuple[PromptEntry, ...]:
    """Each pre-connected Handle, its server and how its connection went.

    The first ``mcp.connect`` code made for a server is the one its first
    CodeRun made before its code ran.
    """

    lines: list[PromptEntry] = []
    for public_name, server in servers.items():
        page = RowPage(lookup=("connects_to", server), limit=1)
        first = next((made for _number, made in rows.page(OPERATION, page)), None)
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
        line = f"{public_name}: MCP server {server!r}, {status}"
        description = "" if descriptions is None else descriptions.get(server, "")
        if description:
            line = (
                f"{line} — "
                f"{clip_cell(description, _AHEAD_DESCRIPTION_CHARS, at_word=True)}"
            )
        lines.append(PromptEntry(name=server, text=line))
    return tuple(lines)


__all__ = [
    "mcp_connected_ahead_lines",
    "mcp_public_name",
    "mcp_servers_connected_ahead",
]
