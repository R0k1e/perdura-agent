"""The error a failed Task commits."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_limit import RunLimit
from perdura.kernel.execution.models import (
    ErrorCategory,
    ModelRequestFailure,
    omit_absent_model_failure,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
)


class RunFailure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category: ErrorCategory
    # What logs and the Dashboard read.
    developer: DeveloperDiagnostic
    exit_code: int = Field(gt=0)
    # What the Agent and a parent Context reading its child's result Handle
    # read, assigned where the failure is built.
    agent_sentence: str = Field(min_length=1)
    # The typed failure of the model request that ended the Task, when one did.
    model_failure: ModelRequestFailure | None = None
    # The declared limit that ended the Task, when one did; only a
    # `SYSTEM_LIMIT` ending states one.
    limit: RunLimit | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_fields(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        fields = omit_absent_model_failure(handler(self), self.model_failure)
        if self.limit is None:
            fields.pop("limit", None)
        return fields


class InferenceRequestFailed(ValueError):
    """A model request that ended its Inference, with what the request recorded."""

    def __init__(
        self,
        summary: str,
        *,
        agent_sentence: str,
        model_failure: ModelRequestFailure | None,
        limit: RunLimit | None = None,
    ) -> None:
        super().__init__(summary)
        self.agent_sentence = agent_sentence
        self.model_failure = model_failure
        # The declared limit that ended it, when one did.
        self.limit = limit


class RunPluginsUnavailable(RuntimeError):
    """The Plugins a Run is pinned to cannot be loaded in this Host."""


@unique
class RunFailureClaimOrigin(StrEnum):
    """Who ended this Task as failed.

    Every producer of a Task failure states one member, and the durable
    `task.failed` fact carries it, so a reader never infers who failed a Task
    from the shape or the wording of its error.

    `AGENT_CLAIMED` is the Agent's own `raise RunFailed(...)`, leaving its
    Step uncaught; it is the one failure the home Job's root
    Task refuses as a claim. `SYSTEM_LIMIT` is the runtime
    ending the Task because a limit the configuration declares was reached,
    and its failure names that `RunLimit`: the no-progress ceiling, a compute
    ceiling the Host installed around a Step, a Step's compute deadline, or a
    context window with no turn left to evict.
    `SYSTEM_TERMINAL` is every other runtime ending: a provider or MCP
    failure, an executor or sandbox fault, a Step exit the Job could not
    record.
    """

    AGENT_CLAIMED = "agent_claimed"
    SYSTEM_LIMIT = "system_limit"
    SYSTEM_TERMINAL = "system_terminal"


def require_limit_origin(error: RunFailure, origin: RunFailureClaimOrigin) -> None:
    """Refuse a failure that names a limit but was not ended by one."""

    if error.limit is not None and origin is not RunFailureClaimOrigin.SYSTEM_LIMIT:
        raise ValueError(
            "A Run failure names a limit only when a declared limit ended it; "
            f"limit={error.limit.value!r} origin={origin.value!r}"
        )


__all__ = [
    "RunFailure",
    "RunFailureClaimOrigin",
    "RunPluginsUnavailable",
    "require_limit_origin",
]
