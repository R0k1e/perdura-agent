"""The Command that records one Step's decision request.

Every other syscall is recorded by the generic `RecordSyscallRequest`, whose
shape, receipts and fingerprints this command leaves untouched. A Step's
`model.infer` request is the one request that carries an input too large to
keep in state -- the whole `AgentPromptSnapshot` -- so it is issued by a
command of its own that carries that input beside a producer-computed digest
of it, and fingerprints the digest instead of the body.

The request reduction is the one `reduce_syscall_message` already performs for
`syscall.requested`, so both commands commit the same fact through the same
reducer.
"""

from __future__ import annotations

from hashlib import sha256
from typing import Annotated

from perdura.abi.execution.syscall import (
    OperationOrigin,
    OperationState,
    SyscallRequest,
    require_run_id,
)
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.execution.step_prompt_record import StepPromptRecord
from perdura.kernel.messaging.json_codec import canonical_model_json
from perdura.kernel.syscall.messages import (
    SYSCALL_REQUESTED,
    SyscallRequested,
    reduce_syscall_message,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
)

RECORD_STEP_DECISION_REQUEST = CommandName("syscall.record_step_decision_request")

_RetainedInput = Annotated[
    JsonValue,
    ExternalProtocolData(protocol="syscall.retained-request-input"),
]
_DefinitionBlob = Annotated[
    JsonValue,
    ExternalProtocolData(protocol="syscall.prompt-definition"),
]


class _RetainedInputHolder(BaseModel):
    """One retained input, canonicalized by the shared model JSON codec."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: _RetainedInput


def digest_retained_input(retained_input: JsonValue) -> str:
    """The producer's own digest of the retained request input.

    Canonical JSON, the same form the state store hashes its records in, so
    two equal inputs digest equally whatever order their keys arrived in.
    The Host that builds the request is the sole producer and computes this
    once; nothing recomputes it from the body afterwards, which is the whole
    point of carrying it -- a fingerprint that re-derived the digest would
    canonicalize the megabytes the digest exists to stand in for.
    """

    return sha256(
        canonical_model_json(_RetainedInputHolder(value=retained_input)).encode("utf-8")
    ).hexdigest()


class StepDecisionRequestFingerprint(BaseModel):
    """What identifies one decision request, with the body named by its digest.

    The retained input is named by `retained_input_sha256` rather than
    projected, so fingerprinting a multi-megabyte request costs what
    fingerprinting a compact one costs. The append envelope (`message_id`,
    `occurred_at`) is excluded exactly as the default projection excludes it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    context_id: ContextId
    run_id: RunId
    origin: OperationOrigin
    request: SyscallRequest
    retained_input_sha256: str
    prompt: StepPromptRecord
    deadline_at: OccurredAt | None


class RecordStepDecisionRequest(BaseModel):
    """Record one Step's model decision request, with its retained input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    context_id: ContextId
    run_id: RunId
    origin: OperationOrigin
    request: SyscallRequest
    retained_input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prompt: StepPromptRecord
    definition: _DefinitionBlob = None
    message_id: MessageId
    occurred_at: OccurredAt
    deadline_at: OccurredAt | None

    @field_validator("run_id")
    @classmethod
    def _validate_run_id(cls, value: RunId) -> RunId:
        return require_run_id(value)


def project_step_decision_request_fingerprint(data: BaseModel) -> BaseModel:
    """Project one decision request onto its identity, naming the body's digest."""

    if not isinstance(data, RecordStepDecisionRequest):
        raise ValueError(
            "project_step_decision_request_fingerprint: unexpected command input; "
            f"model={type(data).__qualname__}"
        )
    return StepDecisionRequestFingerprint(
        operation_id=data.operation_id,
        context_id=data.context_id,
        run_id=data.run_id,
        origin=data.origin,
        request=data.request,
        retained_input_sha256=data.retained_input_sha256,
        prompt=data.prompt,
        deadline_at=data.deadline_at,
    )


def decide_record_step_decision_request(
    command: RecordStepDecisionRequest,
    state: OperationState,
    *,
    origin_is_active: bool,
) -> tuple[Message, ...]:
    """Emit the one `syscall.requested` fact a Step's decision commits."""

    if not origin_is_active:
        raise ValueError(
            "syscall.step_decision_command.decide_record_step_decision_request: "
            "request requires an active Step or Code Operation origin; "
            f"run_id={command.run_id!r} origin={command.origin!r}"
        )
    message = Message(
        meta=MessageMeta(
            id=command.message_id,
            name=SYSCALL_REQUESTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
            ),
            at=command.occurred_at,
            caused_by=None,
        ),
        data=SyscallRequested(
            operation_id=command.operation_id,
            context_id=command.context_id,
            run_id=command.run_id,
            origin=command.origin,
            request=command.request,
            deadline_at=command.deadline_at,
            host_handle_source_operation_id=None,
            prompt=command.prompt,
            definition=command.definition,
        ),
    )
    reduce_syscall_message(state, message)
    return (message,)


__all__ = [
    "RECORD_STEP_DECISION_REQUEST",
    "RecordStepDecisionRequest",
    "StepDecisionRequestFingerprint",
    "decide_record_step_decision_request",
    "digest_retained_input",
    "project_step_decision_request_fingerprint",
]
