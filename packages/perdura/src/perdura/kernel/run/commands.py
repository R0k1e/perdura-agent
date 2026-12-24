"""How a recorded Step left its Run."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal

from perdura.abi.execution.python_value import HandleResultRef, PythonValueRef
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.kernel.run.failure import (
    RunFailure,
    RunFailureClaimOrigin,
    require_limit_origin,
)
from perdura.primitive.identities import (
    MessageId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class RunTransitionKind(StrEnum):
    CONTINUE = "continue"
    RETURN = "return"
    FAIL = "fail"
    WAIT = "wait"


class RunContinue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.CONTINUE] = RunTransitionKind.CONTINUE


class RunReturn(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.RETURN] = RunTransitionKind.RETURN
    value: PythonValueRef | HandleResultRef


class RunFail(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.FAIL] = RunTransitionKind.FAIL
    error: RunFailure
    origin: RunFailureClaimOrigin

    @model_validator(mode="after")
    def _a_limit_is_a_limit_ending(self) -> RunFail:
        require_limit_origin(self.error, self.origin)
        return self


class RunWait(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: Literal[RunTransitionKind.WAIT] = RunTransitionKind.WAIT
    message_ids: tuple[MessageId, ...]
    reason: RunWaitReason | None = None


RunTransition = Annotated[
    RunContinue | RunReturn | RunFail | RunWait, Field(discriminator="kind")
]
