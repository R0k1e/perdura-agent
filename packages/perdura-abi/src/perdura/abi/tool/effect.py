"""The declared effect of one agent-visible callable.

Its own module because an Operation's request records it
(`perdura.abi.execution.syscall.SyscallRequest.tool_effect`), and the tool
specification module depends on execution contracts.
"""

from __future__ import annotations

from enum import StrEnum


class ToolEffect(StrEnum):
    """Declared effect of one agent-visible callable on the outside world.

    This is the single authority a check-context filter reads to decide
    whether a callable may run inside an observation-only context. ``MUTATE`` is the
    default: an unmarked callable is merely absent from an observation-only surface
    rather than dangerously present there. A delegating surface whose real effect is
    decided remotely (e.g. ``mcp.call``) stays ``MUTATE`` by definition.
    """

    OBSERVE = "observe"
    MUTATE = "mutate"


__all__ = ["ToolEffect"]
