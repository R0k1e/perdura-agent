"""What a step decided about its own end, kept where Agent code cannot reach.

Both verdicts an Agent can express — returning a result and parking — unwind
through a ``BaseException`` raised inside the Agent's own frames, and
``except BaseException`` is legal code. Recording the verdict at the moment it
is expressed means a caught signal loses only its delivery, not its meaning.

The step body cannot instead be wrapped in a function to give ``return`` a real
return point: that turns every top-level binding into ``STORE_GLOBAL``, which
CPython services with ``PyDict_SetItem`` and which therefore never reaches the
namespace's ``__setitem__`` — the one place durable state is accounted for.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

# Type-boundary rationale: the value an Agent returns is authored at runtime by
# Agent code; its schema is validated at the finish boundary, not here.
type AgentReturnValue = Any


class StepVerdictKind(Enum):
    """How a step said it ends."""

    FINISH = "finish"
    SUSPEND = "suspend"


@dataclass(frozen=True)
class RecordedStepVerdict:
    """One step's recorded intent to end, and the payload it carries.

    A later verdict replaces an earlier one: what the Agent expressed last is
    what it meant.
    """

    kind: StepVerdictKind
    payload: AgentReturnValue = None
    # Set for a suspend the Host asked for because a call of this Step stopped
    # waiting for an approval; the Step ends waiting for it.
    awaiting_approval: bool = False


__all__ = [
    "AgentReturnValue",
    "RecordedStepVerdict",
    "StepVerdictKind",
]
