"""The one rendering of a registered WorkWait, beside the model that owns it.

A wait reaches the Agent already rendered, as a display scalar beside the
structured registration that stays the authority. This module is the sole
implementation, and it lives here because ``wait.py`` -- the module that
defines ``WorkWait`` -- is its owner: ``perdura.plugins`` never imports
``perdura.kernel`` and ``perdura.kernel`` never imports ``perdura.plugins``,
so the Handle that carries the display value cannot render it and the kernel
projection that answers the Handle must.
"""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationOutcome, OperationState
from perdura.abi.temporal import render_iso_timestamp
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageWorkWait,
    OperationWorkWait,
    WorkWait,
)


def render_work_wait(
    wait: WorkWait,
    *,
    user_timezone: str | None,
    operations: OperationState | None = None,
) -> str:
    """State one registered wait as one line of display text.

    A deadline states an ISO timestamp in the Task's effective timezone
    through the same ``render_iso_timestamp`` the mailbox uses for
    ``meta.at``, never the raw epoch value the stored ``OccurredAt`` is. An
    unset timezone resolves to UTC inside that function, so the value is an
    ISO timestamp in every case.
    """

    if isinstance(wait, DeadlineWorkWait):
        due_at = render_iso_timestamp(float(wait.due_at), timezone_name=user_timezone)
        return f"deadline due_at={due_at}"
    if isinstance(wait, OperationWorkWait):
        fields = [
            f"all of {len(wait.operation_ids)} Handle"
            + ("s" if len(wait.operation_ids) != 1 else "")
        ]
        if operations is not None:
            records = [
                operations.require(operation_id) for operation_id in wait.operation_ids
            ]
            counts = {outcome: 0 for outcome in OperationOutcome}
            pending = 0
            for record in records:
                if record.outcome is None:
                    pending += 1
                else:
                    counts[record.outcome] += 1
            terminal = len(records) - pending
            summary = [
                f"{count} {outcome.value}" for outcome, count in counts.items() if count
            ]
            if pending:
                summary.append(f"{pending} pending")
            fields.append(f"{terminal}/{len(records)} settled ({', '.join(summary)})")
        if wait.deadline_at is not None:
            deadline = render_iso_timestamp(
                float(wait.deadline_at), timezone_name=user_timezone
            )
            fields.append(f"deadline_at={deadline}")
        return "; ".join(fields)
    if not isinstance(wait, MessageWorkWait):
        raise TypeError(
            "work.wait_render.render_work_wait: unsupported wait; "
            f"actual_type={type(wait).__name__!r}"
        )
    fields: list[str] = []
    if len(wait.matches) == 1:
        match = wait.matches[0]
        if match.reply_to is not None:
            fields.append("reply to the current interaction")
        if match.awaited_identity is not None:
            fields.append(f"a {match.awaited_identity.kind.value} event")
        elif match.cel_condition is not None:
            fields.append(f"condition: {match.cel_condition.expression}")
    else:
        # A conjunctive wait states its arity and what it is awaiting, not its
        # matching expressions. Sixteen awaited downloads are sixteen CEL
        # strings differing only in an operation id: printing them would bury
        # the one fact the Agent reads this line for, which is how many things
        # it is still waiting on.
        fields.append(f"all of {len(wait.matches)} events")
        kinds = sorted(
            {
                match.awaited_identity.kind.value
                for match in wait.matches
                if match.awaited_identity is not None
            }
        )
        if kinds:
            fields.append(f"awaiting={','.join(kinds)}")
    if wait.deadline_at is not None:
        deadline = render_iso_timestamp(
            float(wait.deadline_at), timezone_name=user_timezone
        )
        fields.append(f"deadline_at={deadline}")
    return "; ".join(fields)


__all__ = ["render_work_wait"]
