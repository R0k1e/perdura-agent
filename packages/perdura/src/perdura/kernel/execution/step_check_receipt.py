"""What a Step's passing checks come back as, and what one line may cost.

A passing ``verify`` call used to leave the Agent nothing: nothing printed,
nothing delivered, and no trace on any later Step. This module declares the
one item per Step that answers it -- its Message name, its payload, and the
line format and bounds that keep it small enough to ride every Step that
checks anything.

Its source is the Step's own tool-call audit trail. Every ``verify`` call is
a registered ``LOCAL`` Tool call, so the pass receipt the
sandbox hands the audit already crosses to the Host inside
``StepExecutionRecord.tool_calls``; ``step_check_receipt_assembly`` reads it
there and nowhere else.

The bounds are split across two modules on purpose and the split is not a
duplication: ``perdura.abi.execution.verification`` bounds what one *receipt*
may carry, because that is where the receipt is built and where the audit row's
size is decided, and this module bounds what one *line* and one Step's *set of
lines* may be, because that is the Agent-visible rendering. Each number appears
once.
"""

from __future__ import annotations

from perdura.abi.execution.verification import VerifyPassReceipt
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.primitive.identities import ContextId, RunId, SchemaVersion, StepId
from perdura.primitive.text import clip_cell
from pydantic import BaseModel, ConfigDict, Field

STEP_CHECK_RECEIPT = parse_message_name("step.check_receipt")

# One Step's whole receipt, and one line of it. A Step that checks in a loop
# would otherwise spend its next Step's mailbox on the same sentence many
# times, which is the failure a per-call item would have; the count that did
# not fit is stated instead (CHKRCPT-004).
MAX_CHECK_RECEIPT_LINES = 8
CHECK_RECEIPT_LINE_CHARACTERS = 140


class StepCheckReceipt(BaseModel):
    """The canonical fact: this Task's Step passed these checks.

    ``lines`` is the Agent-visible rendering itself, already bounded, rather
    than a structure a presentation renders a second time. The line format and
    its bounds are the contract (CHKRCPT-004), so rendering it once, where the
    bound is applied, is what keeps the recorded fact and the rendered item the
    same text.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    run_id: RunId
    step_id: StepId
    lines: tuple[str, ...] = Field(min_length=1)
    # How many further passing calls this Step made that no line names. A
    # truncated receipt states what it left out rather than reading as a small
    # one.
    checks_not_listed: int = Field(default=0, ge=0)


def check_receipt_line(receipt: VerifyPassReceipt) -> str:
    """One passing call's line, bounded.

    The receipt's own label arrives already bounded; what is decided here is
    the sentence and the whole line's ceiling.
    """

    return clip_cell(f"verify ok '{receipt.label}'", CHECK_RECEIPT_LINE_CHARACTERS)


def step_check_receipt_message_definition(
    reducer: MessageReducer,
) -> MessageDefinition:
    return MessageDefinition(
        name=STEP_CHECK_RECEIPT,
        scope=MessageScope.CONTEXT,
        payload=StepCheckReceipt,
        schema_version=SchemaVersion(1),
        reducer=reducer,
    )


__all__ = [
    "CHECK_RECEIPT_LINE_CHARACTERS",
    "MAX_CHECK_RECEIPT_LINES",
    "STEP_CHECK_RECEIPT",
    "StepCheckReceipt",
    "check_receipt_line",
    "step_check_receipt_message_definition",
]
