"""Keep the context sections current as each fact commits.

Called once for every committed Context message, in the same transaction:
a message, the model's own closing text, submitted code and its settlement
append to the tail; a Maintenance inference's admission freezes a staged
revision and its end publishes or discards it; a change of a WorkItem an
entry cites asks for Maintenance. Nothing here reads
raw records: every input is the committed message or the current state.
"""

from __future__ import annotations

from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.json import JsonObject
from perdura.kernel.context.code_run_state import (
    ENDED_WITH_ITS_CODE,
    CodeRunSettlement,
)
from perdura.kernel.context.context_sections import (
    BUDGET_REASON_PREFIX,
    MAINTENANCE_REQUEST_LIMIT,
    ContextEntry,
    ContextSections,
    context_entry_id,
)
from perdura.kernel.context.entry_text import entry_showing, read_whole
from perdura.kernel.context.rows import CODE_RUN_RECORD, OPERATION
from perdura.kernel.execution.workspace_changes import render_workspace_changes
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.json import canonical_json
from perdura.primitive.text import MAILBOX_ITEM_TEXT_CHAR_LIMIT, Keep, fold_text

MESSAGE_KIND = "message"
THOUGHT_KIND = "thought"
CODE_KIND = "code"
SETTLEMENT_KIND = "settlement"


def fact_entry_id(kind: str, source: str) -> str:
    """The id of the tail entry one committed fact appends."""

    return context_entry_id("tail", kind, source)


def settlement_extra_detail(settlement: CodeRunSettlement) -> str | None:
    """Guidance in `settlement.detail` not already present in `settlement.traceback`."""

    if not settlement.detail or settlement.outcome.value == "succeeded":
        return None
    if not settlement.traceback:
        return settlement.detail
    if settlement.detail in settlement.traceback:
        return None
    first, sep, rest = settlement.detail.partition("\n")
    if sep and first in settlement.traceback:
        return rest or None
    return settlement.detail


def tool_gists(
    rows: RowReader, settlement: CodeRunSettlement
) -> tuple[JsonObject, ...]:
    """Read the tool's report once per invocation. A shown page has its own display."""
    record = rows.get(CODE_RUN_RECORD, str(settlement.claim.code_run_id))
    calls = rows.where(OPERATION, "claim", str(settlement.claim.claim_id))
    shown = (
        {item.operation_id for item in record.shown} if record is not None else set()
    )
    shown_calls = {
        op.request.invocation_key for op in calls if op.operation_id in shown
    }
    gists: list[JsonObject] = []
    for op in calls:
        if (
            op.request.name != TOOL_OUTCOME_SYSCALL
            or op.request.invocation_key in shown_calls
            or op.result is None
            or op.result.value is None
        ):
            continue
        value = op.result.value
        text = canonical_json(value)
        if len(text) > MAILBOX_ITEM_TEXT_CHAR_LIMIT:
            value = fold_text(
                text,
                limit=MAILBOX_ITEM_TEXT_CHAR_LIMIT,
                keep=Keep.BOTH,
                where=read_whole(op.operation_id),
            ).text
        gists.append({"name": op.request.tool_name, "gist": value})
    return tuple(gists)


def settlement_text(
    settlement: CodeRunSettlement, gists: tuple[JsonObject, ...] = ()
) -> str:
    lines = [f"{settlement.claim.code_run_id} {settlement.outcome.value}"]
    if settlement.value_excerpt is not None:
        value = settlement.value_excerpt
        lines.append(f"value:\n{value}" if "\n" in value else f"value: {value}")
    if settlement.stdout_tail:
        lines.append(f"stdout:\n{settlement.stdout_tail}")
    if settlement.stderr_tail:
        lines.append(f"stderr:\n{settlement.stderr_tail}")
    if settlement.traceback:
        lines.append(settlement.traceback)
    if (extra := settlement_extra_detail(settlement)) is not None:
        lines.append(extra)
    if settlement.decision is not None:
        lines.append(f"needs decision: {settlement.decision.reason}")
    for operation in settlement.operations:
        outcome = (
            "waits for an approval, which continues it without this code"
            if operation.waits_for_approval
            else ENDED_WITH_ITS_CODE
            if operation.ended_with_its_code
            else operation.ending
        )
        lines.append(f"operation {operation.name}: {outcome}")
    lines.extend(canonical_json(gist) for gist in gists)
    if settlement.workspace_changes is not None:
        lines.append(
            "changed while this code ran: "
            + render_workspace_changes(settlement.workspace_changes)
        )
    if settlement.context_notes:
        lines.extend(("context:", *settlement.context_notes))
    return "\n".join(lines)


def settlement_entry(
    settlement: CodeRunSettlement, gists: tuple[JsonObject, ...] = ()
) -> ContextEntry:
    return entry_showing(
        fact_entry_id(SETTLEMENT_KIND, str(settlement.claim.code_run_id)),
        SETTLEMENT_KIND,
        settlement_text(settlement, gists),
        sources=(str(settlement.claim.code_run_id),),
    )


def discard_maintenance(sections: ContextSections) -> ContextSections:
    """Drop a failed or interrupted Maintenance revision; its requests return.

    A request starts Maintenance by itself only once, so a returned one waits
    for the Context to go idle. A budget request is dropped instead: another
    crossing must come from new work.
    """

    staged = sections.head.maintenance
    if staged is None:
        return sections
    head = sections.head
    return sections.model_copy(
        update={
            "head": head.model_copy(
                update={
                    "maintenance": None,
                    "requests": (
                        *(
                            request.model_copy(update={"urgent": False})
                            for request in staged.requests
                            if not request.reason.startswith(BUDGET_REASON_PREFIX)
                        ),
                        *head.requests,
                    )[-MAINTENANCE_REQUEST_LIMIT:],
                }
            )
        }
    )


__all__ = [
    "CODE_KIND",
    "MESSAGE_KIND",
    "SETTLEMENT_KIND",
    "THOUGHT_KIND",
    "discard_maintenance",
    "fact_entry_id",
    "settlement_entry",
    "settlement_extra_detail",
    "settlement_text",
]
