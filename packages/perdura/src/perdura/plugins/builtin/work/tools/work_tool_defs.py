"""Agent tools over the canonical Context-owned Work Command and WorkState surface."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from perdura.abi.execution import work_claim
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.done_when import DoneWhenDeclaration
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.work_claim import (
    ClaimValidationError,
    claim_clauses,
    require_declared_claim,
)
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolEffect,
    ToolGist,
    ToolTier,
)
from perdura.plugins.builtin.work.tools.contracts import (
    _message_id_from_tool_value,
)
from perdura.plugins.builtin.work.tools.work_handle import WorkItemHandle

_EMPTY_REFS: Final[list[object]] = []


def work_item_handle_from_data(item: JsonObject) -> WorkItemHandle:
    raw_refs = item.get("ref_records")
    refs = (
        tuple(
            {str(key): value for key, value in ref.items()}
            for ref in raw_refs
            if isinstance(ref, dict)
        )
        if isinstance(raw_refs, list | tuple)
        else ()
    )
    raw_displays = item.get("ref_displays")
    raw_wait = item.get("active_wait")
    active_wait = (
        {str(key): value for key, value in raw_wait.items()}
        if isinstance(raw_wait, dict)
        else None
    )
    return WorkItemHandle(
        work_item_id=str(item["work_item_id"]),
        context_id=str(item["context_id"]),
        goal=str(item["goal"]),
        done_when=claim_clauses(item.get("done_when")),
        phase=str(item.get("phase") or "ready"),
        ref_records=refs,
        ref_displays=(
            tuple(display for display in raw_displays if isinstance(display, str))
            if isinstance(raw_displays, list | tuple)
            else ()
        ),
        active_wait=active_wait,
        result=validate_json_object_projection(
            item["result"], location="WorkItem result"
        )
        if isinstance(item.get("result"), dict)
        else None,
    )


def _require_refs(refs: object) -> Sequence[object]:
    """Accept the list the caller passed, including an empty one.

    Omission is normalized to an empty list by the create boundary.
    """

    if isinstance(refs, list):
        return refs
    raise TypeError(f"work.create: refs must be a list; got {type(refs).__name__}")


@builtin_tool(module="work")
class WorkCreateTool(Tool):
    """Create one explicit WorkItem through the canonical work.create Command."""

    contract = tool_contract(
        name="create",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"work.create"}),
        ),
        description=(
            "Create the item before starting the work it covers. "
            "Time and cost count toward an item only while it is open. "
            "goal is the one-line label for the item, not the completion "
            "condition. "
            "done_when is one sentence stating the result that must hold -- "
            "never a restatement of goal, never Python, never executed; a "
            f"list of exactly {work_claim.MAX_CLAIM_CLAUSES} sentence is accepted. The sentence "
            f"is limited to {work_claim.MAX_CLAIM_UTF8_BYTES} UTF-8 bytes; empty "
            "or a mapping is refused. "
            "refs cites the mailbox Message items this work answers, such as "
            "me.mailbox[step][index]. Cite me.context for work commissioned by "
            "the opening goal. The receipt shows the cited request. "
            "Bind the returned Handle to a public name."
        ),
        signature=(
            "await work.create(goal: str, *, done_when: str | list[str], "
            "refs: list[object] = []) -> WorkItemHandle"
        ),
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="WorkItemHandle",
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        goal: str,
        *,
        done_when: str | list[str],
        refs: list[object] = _EMPTY_REFS,
    ) -> WorkItemHandle:
        try:
            claim = require_declared_claim(
                done_when, declared_by=DoneWhenDeclaration.WORK_CREATE
            )
        except ClaimValidationError:
            raise
        cited = _require_refs(refs)
        result = await get_sandbox_ctx().sys_call(
            "work.create",
            {
                "goal": goal,
                "initial_refs": [_message_id_from_tool_value(item) for item in cited],
                "done_when": list(claim),
            },
        )
        return _handle_from_result(result, operation="work.create")


def _handle_from_result(result: object, *, operation: str) -> WorkItemHandle:
    if not isinstance(result, dict):
        raise RuntimeError(
            f"{operation}: expected a WorkItem view mapping; "
            f"value_type={type(result).__name__!r}"
        )
    result_map = {str(key): value for key, value in result.items()}
    raw_item = result_map.get("work_item", result_map)
    if not isinstance(raw_item, dict):
        raise RuntimeError(f"{operation}: response lacks work_item; result={result!r}")
    return work_item_handle_from_data(
        validate_json_object_projection(
            raw_item,
            location=f"{operation} work_item",
        )
    )


__all__ = ["WorkCreateTool", "work_item_handle_from_data"]
