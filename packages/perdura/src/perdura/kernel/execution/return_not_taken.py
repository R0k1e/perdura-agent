"""What a Step whose `return` was not taken, or was refused, tells its Agent.

A `return` is not taken for one of five reasons. Four are read from the Step
body before it runs: the return is not the body's last statement; its value
reads a name this Step bound or changed inside a composed expression; it
returns a name whose value this Step took from an awaited call; or its value
holds a construct that produces a new value. The fifth is decided where the
return is reached: the value is admissible and this Step produced output
its Agent has not read. Either way the block ran, and the `return` fails the
Step at its own line.

The failure is an expected one. It states which condition applied, names what
in the return decided it, says what ends the goal instead and, when the value
row was minted, gives the label that row carries, which is how the Agent finds
it wherever the row is rendered. It does not copy that row's gist.

A return that is taken can still be refused by its shape: `None` where the
Context declares a return contract, or a value where it declares none. The
refusal of a bare return names the contract by the excerpt fixed at creation,
the text `[Me]` renders as `me.context.returns`.

Each condition has its own developer `summary`. The summary is part of what a
Step observed, so it names the line and the condition and never a construct or
a value: a repeat that returns a different value under the same condition is
still the same observation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.execution.canonical_code import (
    ReturnConstruct,
    ReturnConstructKind,
    ReturnNotTaken,
    ReturnNotTakenReason,
)

if TYPE_CHECKING:
    from perdura.kernel.execution.models import StepError

_ROW_LABEL = "return not taken at line {line}:"
# How the summary and the Agent's sentence of a not-taken return both begin.
_LEAD = "Return not taken at line "
# How many constructs one sentence names before it counts the rest.
_NAMED_CONSTRUCTS = 3


def return_not_taken_summary(line: int, reason: ReturnNotTakenReason) -> str:
    """The developer sentence: the line and the condition, never the value."""

    match reason:
        case ReturnNotTakenReason.NOT_LAST_STATEMENT:
            rule = "the return is not the Step body's last top-level statement."
        case ReturnNotTakenReason.NAME_FROM_THIS_STEP:
            rule = "the returned value reads a name this Step bound or changed."
        case ReturnNotTakenReason.UNSEEN_VALUE:
            rule = (
                "the returned name holds a value this Step took from an awaited call."
            )
        case ReturnNotTakenReason.PRODUCED_VALUE:
            rule = "the returned value is produced inside the return expression."
        case ReturnNotTakenReason.UNREAD_OUTPUT:
            rule = "the Step holding this return produced output not yet read."
    return f"{_LEAD}{line}: {rule}"


@dataclass(frozen=True)
class ReturnShapeRefusal:
    """A taken return whose value the Context's declared shape refuses."""

    summary: str
    sentence: str


_CONTRACTED_NONE_SUMMARY = (
    "Return refused: None returned where the Context declares a return contract."
)
_UNDECLARED_VALUE = ReturnShapeRefusal(
    summary="Return refused: a value returned where the Context declares no return shape.",
    sentence="This Context has no return shape: use a bare return, with no value. "
    "To communicate a value, send a message before the bare return.",
)


def return_shape_refusal(
    *, returned_none: bool, contract_excerpt: str | None
) -> ReturnShapeRefusal | None:
    """Why a taken goal return is refused by its shape alone, if it is.

    ``contract_excerpt`` is the declared contract's excerpt, or None when the
    Context declares none. A value that fails a declared contract's fields is
    the contract validator's to state, not this one's.
    """

    if contract_excerpt is not None and returned_none:
        return ReturnShapeRefusal(
            summary=_CONTRACTED_NONE_SUMMARY,
            sentence="A bare return cannot end this goal: return a value matching "
            f"me.context.returns, {contract_excerpt}.",
        )
    if contract_excerpt is None and not returned_none:
        return _UNDECLARED_VALUE
    return None


def is_return_not_taken(error: StepError) -> bool:
    """Whether a Step error is a `return` that was not taken.

    The one reader of the wording this module writes. The Agent's call result
    leads such a Step as partial and the Dashboard reads its status as partial;
    the stored terminal stays failed and the error carries no field for it.
    """

    return error.return_not_taken


def value_row_text(line: int, text: str) -> str:
    """The complete labelled observation carrying the would-be value.

    The failure sentence names the item by this label and does not copy the
    value. The label stays on the row so the value is still readable there.
    """

    return f"would have returned (line {line}):\n{text}"


def _construct_phrase(construct: ReturnConstruct) -> str:
    match construct.kind:
        case ReturnConstructKind.NAME:
            return f"`{construct.name}`"
        case ReturnConstructKind.CALL:
            if construct.name is None:
                return "a call"
            return f"a call to `{construct.name}`"
        case ReturnConstructKind.AWAIT:
            return "an `await`"
        case ReturnConstructKind.COMPREHENSION:
            return "a comprehension"
        case ReturnConstructKind.LAMBDA:
            return "a `lambda`"
        case ReturnConstructKind.NAMED_EXPRESSION:
            return "a `:=` assignment"
        case ReturnConstructKind.YIELD:
            return "a `yield`"


def _listed(constructs: tuple[ReturnConstruct, ...]) -> str:
    phrases = [_construct_phrase(construct) for construct in constructs]
    named = phrases[:_NAMED_CONSTRUCTS]
    if len(phrases) > _NAMED_CONSTRUCTS:
        named.append(f"{len(phrases) - _NAMED_CONSTRUCTS} more")
    if len(named) == 1:
        return named[0]
    return f"{', '.join(named[:-1])} and {named[-1]}"


def _reason_sentence(not_taken: ReturnNotTaken) -> str:
    match not_taken.reason:
        case ReturnNotTakenReason.NOT_LAST_STATEMENT:
            return (
                "it is inside a block or followed by other statements. If work "
                "remains, continue with no top-level return; if the goal is done, "
                "return in a Step of its own."
            )
        case ReturnNotTakenReason.NAME_FROM_THIS_STEP:
            several = len(not_taken.constructs) > 1
            stay = "Those names stay" if several else "That name stays"
            use = "them" if several else "it"
            finish = "those names" if several else "that name"
            return (
                f"its value reads {_listed(not_taken.constructs)}, which this "
                f"step bound or changed. {stay} bound: the next Step uses {use} "
                f"with no top-level return. Only the finishing Step returns {finish}."
            )
        case ReturnNotTakenReason.UNSEEN_VALUE:
            return (
                "its value came from an awaited call in this Step. "
                "Look at the value, then return the name in a later Step."
            )
        case ReturnNotTakenReason.PRODUCED_VALUE:
            return (
                f"its value contains {_listed(not_taken.constructs)}. Bind the "
                "result to a name at the top level. If work remains, continue "
                "with no top-level return; if the goal is done, return that name "
                "in a Step of its own."
            )
        case ReturnNotTakenReason.UNREAD_OUTPUT:
            return (
                "this Step printed output you have not read (shown below). If work "
                "remains, continue with no top-level return; if the goal is done, "
                "return in a Step of its own."
            )


def return_not_taken_sentence(
    *, line: int, not_taken: ReturnNotTaken, value_row_minted: bool
) -> str:
    """What the Agent reads for a return that was not taken."""

    pending = [not_taken]
    reasons: dict[ReturnNotTakenReason, str] = {}
    while pending:
        reason = pending.pop(0)
        reasons.setdefault(reason.reason, _reason_sentence(reason))
        pending.extend(reason.additional)
    sentence = f"{_LEAD}{line}: " + " Also, ".join(reasons.values())
    if value_row_minted:
        sentence += f" The value is shown under 'would have returned (line {line})'."
    return sentence


__all__ = [
    "ReturnShapeRefusal",
    "is_return_not_taken",
    "return_not_taken_sentence",
    "return_not_taken_summary",
    "return_shape_refusal",
    "value_row_text",
]
