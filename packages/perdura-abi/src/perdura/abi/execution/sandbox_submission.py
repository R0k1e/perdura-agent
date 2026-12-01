"""What one submission of a canonical code block to a sandbox is.

``SandboxProcess`` runs a block for three host authorities, and only one of
them is running an Agent's Step. The other two carry no Step identity, and
which authority a block runs for crosses the process boundary as a value
rather than being implied by the call site. These are the values that carry
it across.

A submission is a correlation token, an ordinal, and a kind. The token is
opaque on purpose: it is the Task's ``StepId`` for an Agent Step and the
owning ``OperationId`` for the other two, and nothing downstream may recover
what produced it by reading it: ``check:`` and ``code:`` are names, and reconstructing a
type from a name the runtime itself fabricated makes every future caller's identifier
format load-bearing.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, NewType

from pydantic import BaseModel, ConfigDict, Field

SubmissionToken = NewType("SubmissionToken", str)
"""One submission's correlation token, opaque to every reader of it.

A ``NewType`` rather than a bare ``str`` so a caller cannot pass a `StepId` or
an `OperationId` where a token is expected without saying that it is doing so.
"""


@unique
class SandboxSubmissionKind(StrEnum):
    """Which of the three kinds of code one sandbox submission carries.

    Named rather than reduced to a boolean because the three already exist as
    three call sites and differ in more than whether one condition reaches
    them: a check script runs against a severed namespace, a Code Resource
    program runs under its own operation identity, and only an Agent Step
    carries a Task's real Step identity. A boolean would answer today's
    question and be replaced by the first rule that needs any of the others.
    """

    AGENT_STEP = "agent_step"
    CODE_RESOURCE = "code_resource"


class SandboxSubmission(BaseModel):
    """One block's identity at the sandbox boundary, with no Step vocabulary.

    ``ordinal`` orders submissions within one sandbox residency. An Agent Step
    passes its ``StepSeq``; a check script and a Code Resource program each
    submit exactly one block into a sandbox they created and close again, so
    theirs is zero -- a real count of what came before, not a placeholder
    standing in for an absent Step.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: SandboxSubmissionKind
    token: SubmissionToken = Field(min_length=1)
    ordinal: Annotated[int, Field(ge=0)]


__all__ = [
    "SandboxSubmission",
    "SandboxSubmissionKind",
    "SubmissionToken",
]
