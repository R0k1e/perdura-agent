"""How a Compression Step is requested.

`run.continuation_planner` keeps the aggregate
step/maintenance/compression continuation logic. This module answers only *how*
a compaction request is built once the builder has already decided one is
due; it never decides *whether* one is due itself.
"""

from __future__ import annotations

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
)
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.continuation import RunContinuation, required_attempt
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.special_requests import (
    REQUEST_RUN_COMPRESSION,
    RequestRunCompression,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId

# A failed round applies no compaction, so the crossing that asked for it holds
# and asks again; this many failed rounds in a row end compression for the
# attempt.
MAX_CONSECUTIVE_FAILED_COMPRESSION_ROUNDS = 3


def compression_rounds_exhausted(
    state: ContextState,
    run: RunRecord,
) -> bool:
    """Whether this attempt's latest Compression rounds all failed, enough times.

    Read from the committed terminals of the attempt's Compression Steps,
    newest first, up to the last completed one; a restarted attempt counts
    afresh.
    """

    rounds = sorted(
        (
            (int(step.seq), step.terminal.kind)
            for step in state.steps
            if step.run_id == run.invocation.run_id
            and step.attempt == run.attempt
            and step.mode is StepMode.COMPRESSION
            and step.terminal is not None
        ),
        reverse=True,
    )
    failed_rounds = 0
    for _, kind in rounds:
        if kind is StepTerminalKind.COMPLETED:
            break
        failed_rounds += 1
    return failed_rounds >= MAX_CONSECUTIVE_FAILED_COMPRESSION_ROUNDS


def compression_request_continuation(
    run: RunRecord,
    *,
    plan: CodeHistoryCompactionPlan,
    enabling_message_id: MessageId,
    occurred_at: OccurredAt,
) -> RunContinuation:
    command_id = derive_downstream_command_id(
        enabling_message_id, REQUEST_RUN_COMPRESSION
    )
    return RunContinuation(
        command=Command(
            command_id=command_id,
            name=REQUEST_RUN_COMPRESSION,
            data=RequestRunCompression(
                context_id=run.invocation.context_id,
                run_id=run.invocation.run_id,
                plan=plan,
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context:run-continuation"),
                ),
            ),
        ),
        context_id=run.invocation.context_id,
        run_id=run.invocation.run_id,
        attempt=required_attempt(run),
        occurred_at=occurred_at,
    )


__all__ = [
    "MAX_CONSECUTIVE_FAILED_COMPRESSION_ROUNDS",
    "compression_request_continuation",
    "compression_rounds_exhausted",
]
