"""One MCP tool as its Handle lists it, and the call form its signature states.

The MCP driver produces the row, the Handle returns it from ``list()`` and
recovers positional names from its signature, and a Task's opening brief states
it. The three read one definition of the row and one of the call form, so the
row has one home none of them owns.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

_CALL_PREFIX = "await server.call("
_CALL_SUFFIX = ") -> MCPCallHandle"


class McpToolRow(BaseModel):
    """The five keys of one ``list()`` row, in the order the Agent reads them."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str
    signature: str
    structured: str | None
    annotations: dict[str, object] | None


def mcp_call_signature(name: str, parameters: str) -> str:
    """The call the Agent writes for one tool, from its rendered parameters."""

    arguments = f"{name!r}, {parameters}" if parameters else repr(name)
    return f"{_CALL_PREFIX}{arguments}{_CALL_SUFFIX}"


def mcp_call_arguments(signature: str) -> str | None:
    """What a signature holds between the call's parentheses.

    ``None`` when the text is not the call form ``mcp_call_signature`` writes.
    """

    if not signature.startswith(_CALL_PREFIX) or not signature.endswith(_CALL_SUFFIX):
        return None
    return signature[len(_CALL_PREFIX) : -len(_CALL_SUFFIX)]


__all__ = ["McpToolRow", "mcp_call_arguments", "mcp_call_signature"]
