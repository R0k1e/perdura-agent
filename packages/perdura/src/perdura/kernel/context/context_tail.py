"""Keep the context sections current as each fact commits.

Called once for every committed Context message, in the same transaction:
a message, the model's own closing text, submitted code and its settlement
append to the tail; a Maintenance inference's admission freezes a staged
revision and its end publishes or discards it; a change of a WorkItem an
entry cites asks for Maintenance. Nothing here reads
raw records: every input is the committed message or the current state.
"""

from __future__ import annotations

import json

from perdura.kernel.context.code_run_state import (
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.context_sections import (
    BUDGET_REASON_PREFIX,
    MAINTENANCE_REQUEST_LIMIT,
    ContextEntry,
    ContextSections,
    context_entry_id,
)
from perdura.kernel.execution.write_receipt import agent_visible_receipt

MESSAGE_KIND = "message"
THOUGHT_KIND = "thought"
CODE_KIND = "code"
SETTLEMENT_KIND = "settlement"


def fact_entry_id(kind: str, source: str) -> str:
    """The id of the tail entry one committed fact appends."""

    return context_entry_id("tail", kind, source)


def code_entry(submission: CodeRunSubmission) -> ContextEntry:
    head = str(submission.code_run_id)
    if submission.title is not None:
        head += f" {json.dumps(submission.title, ensure_ascii=False)}"
    return ContextEntry(
        id=fact_entry_id(CODE_KIND, str(submission.code_run_id)),
        kind=CODE_KIND,
        text=f"{head}\n{submission.canonical_code}",
        sources=(str(submission.code_run_id),),
    )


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


def settlement_text(settlement: CodeRunSettlement) -> str:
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
            else "unknown"
            if operation.outcome is None
            else operation.outcome.value
        )
        lines.append(f"operation {operation.name}: {outcome}")
    if settlement.write_receipt is not None:
        lines.append(
            "changed while this code ran: "
            + json.dumps(
                agent_visible_receipt(settlement.write_receipt),
                ensure_ascii=False,
            )
        )
    if settlement.context_notes:
        lines.append("context: " + " ".join(settlement.context_notes))
    return "\n".join(lines)


def settlement_entry(settlement: CodeRunSettlement) -> ContextEntry:
    return ContextEntry(
        id=fact_entry_id(SETTLEMENT_KIND, str(settlement.claim.code_run_id)),
        kind=SETTLEMENT_KIND,
        text=settlement_text(settlement),
        sources=(str(settlement.claim.code_run_id),),
    )


def discard_maintenance(sections: ContextSections) -> ContextSections:
    """Drop a failed or interrupted Maintenance revision; its requests return.

    A request starts Maintenance by itself only once, so a returned one waits
    for the Context to go idle. A budget request is dropped instead: the next
    inference still over budget asks again, under a new identity.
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
                    "budget_requested_for": None,
                }
            )
        }
    )


__all__ = [
    "CODE_KIND",
    "MESSAGE_KIND",
    "SETTLEMENT_KIND",
    "THOUGHT_KIND",
    "code_entry",
    "discard_maintenance",
    "fact_entry_id",
    "settlement_entry",
    "settlement_extra_detail",
    "settlement_text",
]
