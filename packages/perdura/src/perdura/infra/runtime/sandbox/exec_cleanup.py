from __future__ import annotations

from perdura.infra.runtime.sandbox.exec_output import PrintWriter
from perdura.infra.runtime.sandbox.process_state import (
    SandboxProcessContext,
    step_resource_usage,
)
from perdura.infra.runtime.sandbox.syscall_bus import sys_call as _sys_call
from perdura.infra.runtime.sandbox.syscall_bus import write_msg as _write_msg


async def flush_pending_work_item_cancels(
    ctx: SandboxProcessContext,
    ns: object,
) -> None:
    """Commit last-name WorkItem cancels before the Step's exec_result."""

    take = getattr(ns, "take_pending_work_item_cancels", None)
    if not callable(take):
        return
    payloads = take()
    if not isinstance(payloads, list):
        return
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        await _sys_call(ctx, "work.cancel", dict(payload))


async def flush_pending_vfs_writes_or_emit_failure(
    ctx: SandboxProcessContext,
    *,
    seq: int,
    ns: dict[str, object],
    max_var_value_len: int,
    failed_code: str,
) -> bool:
    try:
        tool_calls_raw = getattr(ctx, "_step_tool_calls", [])
        tool_calls = tool_calls_raw if isinstance(tool_calls_raw, list) else []
        await flush_pending_work_item_cancels(ctx, ns)
    except Exception as exc:
        output = ctx.current_output_buf
        text_output = output.getvalue() if isinstance(output, PrintWriter) else ""
        _write_msg(
            ctx,
            {
                "type": "exec_result",
                "seq": seq,
                "exit": "failure",
                "reason": f"Sandbox cleanup failed: {type(exc).__name__}: {exc}",
                "failed_code": failed_code,
                "preceding_code": None,
                "failed_line": None,
                "tool_calls": tool_calls,
                "resource_usage": step_resource_usage(ctx),
                "text_output": text_output,
            },
        )
        return False
    return True
