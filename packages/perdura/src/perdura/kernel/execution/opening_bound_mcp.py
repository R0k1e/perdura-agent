"""The tool rows of an MCP Handle bound when a Task's first Step opens.

An injected MCP server is connected and listed inside the root Task's first
Step, after `run.opening_brief` was minted at admission, so its rows cannot be
an admission fact. The first Step states them in the brief it renders, once the
eager activation has bound the Handle. A Step's Mailbox is fixed
when the Step is admitted, so the rows are stated in an item the admission
committed for them and never become one. The rows are the ones
`MCPHandle.list()` returns, carried on the binding; this module only states
each as the arguments of one call.
"""

from __future__ import annotations

from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    normalize_agent_visible_data,
)
from perdura.abi.plugin.mcp_tool_row import McpToolRow, mcp_call_arguments
from perdura.kernel.execution.opening_brief import (
    MCP_TOOLS_CONTRIBUTOR_ID,
    RUN_OPENING_BRIEF,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
    fit_opening_brief_statements,
)
from pydantic import BaseModel, ConfigDict, Field

BOUND_MCP_CONTRIBUTOR_ID = "bound-mcp"


class BoundMcpHandle(BaseModel):
    """One MCP Handle the first Step bound, with its `list()` rows."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_name: str = Field(min_length=1)
    server_name: str = Field(min_length=1)
    rows: tuple[McpToolRow, ...]


class FailedMcpServer(BaseModel):
    """One eager MCP server the first Step could not connect or list."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    server_name: str = Field(min_length=1)
    reason: str = Field(min_length=1)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _row_subject(row: McpToolRow) -> str:
    """The arguments of one call, the tool's description, its output schema.

    The statement says the call form once, so a row keeps only what the
    signature holds between the parentheses.
    """

    arguments = mcp_call_arguments(row.signature)
    description = _one_line(row.description)
    parts = [repr(row.name) if arguments is None else arguments]
    if description:
        parts.append(f"# {description}")
    if row.structured:
        parts.append(f"structured: {row.structured}")
    return "  ".join(parts)


def _rows_statement(handle: BoundMcpHandle) -> RunOpeningBriefStatement:
    name = handle.public_name
    return RunOpeningBriefStatement(
        contributor_id=BOUND_MCP_CONTRIBUTOR_ID,
        statement=(
            f"{name} is a connected MCPHandle for server "
            f"{handle.server_name!r}. Rows describe tool names and parameter types, not Python expressions. "
            f"For a row named 'tool', bind arguments = {{}} with its required values, then call await {name}.call('tool', **arguments) and await the returned Handle for its result. "
            f"{name}.list() returns any row counted in "
            "subjects_not_listed."
        ),
        subjects=tuple(_row_subject(row) for row in handle.rows),
    )


def _failed_statement(
    failed: tuple[FailedMcpServer, ...],
) -> tuple[RunOpeningBriefStatement, ...]:
    if not failed:
        return ()
    return (
        RunOpeningBriefStatement(
            contributor_id=BOUND_MCP_CONTRIBUTOR_ID,
            statement=(
                "These configured MCP servers did not connect when this Step "
                "opened. `await mcp.connect(<server>)` tries one again."
            ),
            subjects=tuple(
                f"{server.server_name!r}: {_one_line(server.reason)}"
                for server in failed
            ),
        ),
    )


def with_bound_mcp_statements(
    statements: tuple[RunOpeningBriefStatement, ...],
    handles: tuple[BoundMcpHandle, ...],
    failed: tuple[FailedMcpServer, ...] = (),
) -> tuple[RunOpeningBriefStatement, ...]:
    """One item's statements with one more per bound Handle, and the failed servers.

    The budget is that item's own bound. A listed row is always whole: over
    the bound, rows leave from the end and are counted.
    """

    return fit_opening_brief_statements(
        (
            *statements,
            *(_rows_statement(handle) for handle in handles),
            *_failed_statement(failed),
        )
    )


def _item_statements(
    message: AgentVisibleMessage,
) -> tuple[RunOpeningBriefStatement, ...]:
    return RunOpeningBriefStatements.model_validate(message.data).statements


def with_bound_mcp_handles(
    messages: tuple[AgentVisibleMessage, ...],
    handles: tuple[BoundMcpHandle, ...],
    failed: tuple[FailedMcpServer, ...] = (),
) -> tuple[AgentVisibleMessage, ...]:
    """The first Step's mailbox with the bound Handles stated in its brief.

    The item the admission reserved for them states the Handles and nothing
    else. An admission that listed no server reserved none, and the last
    brief item states them beside what it already holds. Only a first
    admission carries a brief; a later attempt's first Step binds the same
    Handles without one, and its mailbox is returned unchanged. An eager
    server that did not connect is named in the same item, with its reason.
    """

    briefs = tuple(
        index
        for index, message in enumerate(messages)
        if message.meta.name == RUN_OPENING_BRIEF
    )
    if not (handles or failed) or not briefs:
        return messages
    reserved = tuple(
        index
        for index in briefs
        if any(
            statement.contributor_id == MCP_TOOLS_CONTRIBUTOR_ID
            for statement in _item_statements(messages[index])
        )
    )
    target = reserved[0] if reserved else briefs[-1]
    kept = () if reserved else _item_statements(messages[target])
    stated = messages[target].model_copy(
        update={
            "data": normalize_agent_visible_data(
                RunOpeningBriefStatements(
                    statements=with_bound_mcp_statements(kept, handles, failed)
                )
            )
        }
    )
    return (*messages[:target], stated, *messages[target + 1 :])


__all__ = [
    "BOUND_MCP_CONTRIBUTOR_ID",
    "BoundMcpHandle",
    "FailedMcpServer",
    "with_bound_mcp_handles",
    "with_bound_mcp_statements",
]
