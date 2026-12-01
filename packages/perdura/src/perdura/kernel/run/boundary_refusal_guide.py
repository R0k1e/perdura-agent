"""A refused boundary states its cases and options in its own sentence.

The report does not repeat those same options as signature guides.
"""

from __future__ import annotations

from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.kernel.run.boundary_refusal import RunBoundaryRefusal


def boundary_refusal_guides(
    refusal: RunBoundaryRefusal,
    snapshot: ToolDocsSnapshot | None,
) -> tuple[str, ...]:
    del refusal, snapshot
    return ()


__all__ = ["boundary_refusal_guides"]
