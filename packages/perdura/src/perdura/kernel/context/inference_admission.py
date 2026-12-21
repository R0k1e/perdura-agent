"""The native Inference request authority admitted with its input."""

from perdura.abi.notice.message import Message, MessageMeta, MessageSource
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.kernel.run.configuration_storage import configuration_ref
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.runtime_projection import run_flags
from perdura.primitive.identities import MessageId, OccurredAt, SchemaVersion

INFERENCE_ADMITTED = parse_message_name("inference.admitted")


def inference_admission_message_id(run_admission_id: MessageId) -> MessageId:
    return MessageId(derive_intent_digest("inference.admitted", str(run_admission_id)))


def admitted_inference_fact(
    state: ContextState,
    run: RunRecord,
    *,
    run_admission_id: MessageId,
    occurred_at: OccurredAt,
    source: MessageSource,
) -> tuple[Message, ...]:
    """Freeze the authority of the actual input as part of its admission."""

    invocation = run.invocation
    original = state.original_invocation(run)
    if original.input_message_id is None or invocation.input_message_id is None:
        # Old fixture admissions can describe a Run without an Inference input.
        # The native dispatcher never starts one as a model request.
        return ()
    message_id = inference_admission_message_id(run_admission_id)
    return (
        Message(
            meta=MessageMeta(
                id=message_id,
                name=INFERENCE_ADMITTED,
                at=occurred_at,
                source=source,
            ),
            data=InferenceAdmission(
                context_id=state.record.context_id,
                origin=ContextInferenceOrigin(
                    run_id=invocation.run_id,
                    operation_id=invocation.operation_id,
                    input_message_id=original.input_message_id,
                ),
                admission_message_id=message_id,
                admitted_at=occurred_at,
                request_message_id=invocation.input_message_id,
                communication_origin=original.communication_origin,
                model_id=run.effective_model_id,
                configuration_ref=configuration_ref(run.configuration),
                request_flags=run_flags(run),
                permission_goal_epoch=run.permission_goal_epoch,
                goal_revision=state.code_runs.goal_revision.value,
                responsible_endpoint_id=run.responsible_endpoint_id,
            ),
        ),
    )


def _reduce(state: ContextState, message: Message) -> ContextState:
    admission = message.data
    if (
        not isinstance(admission, InferenceAdmission)
        or admission.context_id != state.record.context_id
        or admission.admission_message_id != message.meta.id
        or admission.admitted_at != message.meta.at
    ):
        raise ValueError("Inference admission belongs to its exact Context and Message")
    code = state.code_runs
    if (
        code.inference_admission(admission.origin.operation_id) is not None
        or code.admission_for_legacy_run(admission.origin.run_id) is not None
    ):
        raise ValueError("Inference admission identity is already committed")
    return state.model_copy(
        update={
            "code_runs": code.model_copy(
                update={"admissions": (*code.admissions, admission)}
            )
        }
    )


def inference_admission_message_definition() -> MessageDefinition:
    return MessageDefinition(
        name=INFERENCE_ADMITTED,
        scope=MessageScope.CONTEXT,
        payload=InferenceAdmission,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )
