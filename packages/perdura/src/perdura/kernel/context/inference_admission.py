"""The native Inference request authority admitted with its input."""

from perdura.abi.notice.message import MessageSource
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict

INFERENCE_TERMINATED = parse_message_name("inference.terminated")
TERMINATE_INFERENCE = CommandName("inference.terminate")


class InferenceAdmitted(BaseModel):
    """Logical admission and its configuration body for the committing transaction.

    Only the admission is stored in the raw Message. The body goes into the
    existing content-addressed configuration records and is hydrated on replay.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")
    admission: InferenceAdmission
    configuration: ResolvedContext | None = None


class InferenceTerminated(BaseModel):
    """A native inference whose operator or failed dispatch ended its input."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    inference_id: OperationId
    phase: InferencePhase
    failure: RunFailure | None = None


class TerminateInference(InferenceTerminated):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
