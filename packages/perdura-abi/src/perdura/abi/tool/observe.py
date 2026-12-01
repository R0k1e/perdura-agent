"""Read-only observation of a tool's live work content.

A ShellInvocationHandle exposes recent output through ``observe`` and recorded
output through ``history``. These reads use the tool's own kernel operation and
do not consume its asynchronous result. Context goal results are read separately
through AgentHandle.result; execution evidence belongs to Dashboard reads.
"""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.tool.handle import BaseHandle


async def agent_observe(
    handle: BaseHandle,
    *,
    kernel_op: str,
    payload: JsonObject,
    project: Callable[[dict[str, object]], dict[str, object]] | None = None,
) -> dict[str, object]:
    """Read a runtime object's work content via its observe kernel op.

    Non-blocking, non-consuming: sends ``kernel_op`` and returns the projected
    content dict. Unlike get(), observe never waits for completion or mutates the
    handle — it can be called repeatedly while the work is in flight.
    """
    del handle  # observe is identity-addressed via payload; handle kept for symmetry
    ctx = get_sandbox_ctx()
    result = await ctx.sys_call(
        kernel_op,
        validate_json_object_projection(
            dict(payload), location="observe.agent_observe"
        ),
    )
    if not isinstance(result, dict):
        raise RuntimeError(
            f"observe.agent_observe: kernel op {kernel_op!r} returned "
            f"non-dict payload value_type={type(result).__name__!r}"
        )
    projected = {str(key): value for key, value in result.items()}
    return project(projected) if project is not None else projected
