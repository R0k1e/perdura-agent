"""Translate a provider's native code call into a committed queue receipt."""

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.canonical_code import parse_agent_code
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.context.code_run_definitions import (
    RECORD_INFERENCE_REPLY,
    SUBMIT_CODE_RUN,
    CodeRunSubmitted,
    InferenceReplyAnchor,
    InferenceReplyRecorded,
    RecordInferenceReply,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunSubmission,
    ContextInferenceOrigin,
    code_run_id_forms,
)
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
    message_id_forms,
)
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.kernel.run.maintenance_round import MaintainedContextHistory
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, Field

CODE_TOOL_NAME = "code"
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("code-run-submit"),
)


class _CodeArguments(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1)


class CodeSubmissionReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    message_id: MessageId
    call_id: str


class CodeSubmissionWriter(Protocol):
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


class CodeSubmissionReader(Protocol):
    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None: ...


@dataclass(frozen=True)
class RecordedInference:
    completion: ModelCompletion
    receipt: CodeSubmissionReceipt | None


def _inference_submission_id(
    context_id: ContextId, inference_id: OperationId
) -> CommandId:
    return CommandId(
        derive_intent_digest("code-run.submit", str(context_id), str(inference_id))
    )


async def read_model_inference(
    reader: CodeSubmissionReader,
    *,
    context_id: ContextId,
    inference_id: OperationId,
) -> RecordedInference | None:
    command_id = _inference_submission_id(context_id, inference_id)
    # A reply record keys its Message by the command slot; a code submission by
    # its CodeRun identity. Each is stored in the short form or, when recorded
    # before it, in the long one.
    message_id: MessageId | None = None
    found: PositionedMessage | None = None
    for slot in (command_id, CommandId(str(code_run_id_forms(command_id)[0]))):
        for candidate in message_id_forms(slot, 0):
            found = await reader.get_message(context_id, candidate)
            if found is not None:
                message_id = candidate
                break
        if found is not None:
            break
    if found is None or message_id is None:
        return None
    fact = found[2].data
    if isinstance(fact, InferenceReplyRecorded):
        if (fact.context_id, fact.inference_id) != (context_id, inference_id):
            raise ValueError("Recorded reply does not match the inference")
        return RecordedInference(
            completion=ModelCompletion.model_validate(fact.provider_completion),
            receipt=None,
        )
    if (
        not isinstance(fact, CodeRunSubmitted)
        or fact.provider_completion is None
        or fact.context_id != context_id
        or fact.code_run_id not in code_run_id_forms(command_id)
    ):
        raise ValueError("Recorded code submission does not match the inference")
    completion = ModelCompletion.model_validate(fact.provider_completion)
    if len(completion.tool_calls) != 1:
        raise ValueError("Recorded code submission requires one provider call")
    return RecordedInference(
        completion=completion,
        receipt=CodeSubmissionReceipt(
            code_run_id=fact.code_run_id,
            message_id=message_id,
            call_id=completion.tool_calls[0].call_id,
        ),
    )


async def read_code_reply_anchor(
    reader: CodeSubmissionReader,
    *,
    context_id: ContextId,
    code_run_id: CodeRunId,
) -> MessageId | None:
    """Recover a native submission's Dashboard anchor after its queue entry leaves."""
    found: PositionedMessage | None = None
    for candidate in message_id_forms(CommandId(str(code_run_id)), 0):
        found = await reader.get_message(context_id, candidate)
        if found is not None:
            break
    if found is None:
        return None
    fact = found[2].data
    if not isinstance(fact, CodeRunSubmitted) or (
        fact.context_id,
        fact.code_run_id,
    ) != (context_id, code_run_id):
        raise ValueError("Code reply anchor belongs to another submission")
    return fact.conversation_reply_to


async def record_model_reply(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    inference_id: OperationId,
    goal_revision: int,
    completion: ModelCompletion,
    inference_origin: ContextInferenceOrigin | None = None,
    occurred_at: OccurredAt,
    admission_deadline: LocalDeadline,
    reply_to: MessageId | None = None,
) -> None:
    if (
        completion.tool_calls
        or completion.malformed_call
        or completion.additional_calls
    ):
        raise ValueError("A reply record requires a tool-free completion")
    command_id = _inference_submission_id(context_id, inference_id)
    message_id = derive_message_id(command_id, 0)
    anchor = (
        InferenceReplyAnchor(
            input_message_id=reply_to, reply_message_id=derive_message_id(command_id, 1)
        )
        if reply_to is not None
        and completion.content.strip()
        and completion.finish_reason not in {"length", "content_filter", "max_messages"}
        else None
    )
    receipt = await writer.submit(
        context_id,
        Command(
            command_id=command_id,
            name=RECORD_INFERENCE_REPLY,
            data=RecordInferenceReply(
                message_id=message_id,
                occurred_at=occurred_at,
                source=_SOURCE,
                anchor=anchor,
                reply=InferenceReplyRecorded(
                    context_id=context_id,
                    inference_id=inference_id,
                    goal_revision=goal_revision,
                    inference_origin=inference_origin,
                    provider_completion=completion.model_dump(mode="json"),
                ),
            ),
        ),
        deadline=admission_deadline,
    )
    expected = (
        (message_id,) if anchor is None else (message_id, anchor.reply_message_id)
    )
    if len(receipt.message_ids) != len(expected) or any(
        stored not in message_id_forms(command_id, slot)
        for slot, stored in enumerate(receipt.message_ids)
    ):
        raise ValueError("Inference reply returned another command's receipt")


async def submit_model_code(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    inference_id: OperationId,
    goal_revision: int,
    completion: ModelCompletion,
    inference_origin: ContextInferenceOrigin | None = None,
    reply_to: MessageId | None = None,
    maintenance_input: MaintainedContextHistory | None = None,
    occurred_at: OccurredAt,
    code_deadline: OccurredAt,
    admission_deadline: LocalDeadline,
) -> CodeSubmissionReceipt:
    """Acknowledge an accepted native call as soon as the Context commits it."""
    if (
        completion.finish_reason in {"length", "content_filter", "max_messages"}
        or completion.malformed_call is not None
        or completion.additional_calls
        or len(completion.tool_calls) != 1
    ):
        raise ValueError("Code submission requires one complete native tool call")
    if inference_origin is not None and inference_origin.operation_id != inference_id:
        raise ValueError("Code submission must use its originating inference identity")
    call = completion.tool_calls[0]
    if call.name != CODE_TOOL_NAME:
        raise ValueError("Expected the code submission tool")
    args = _CodeArguments.model_validate(call.arguments)
    parsed = parse_agent_code(args.code)
    if parsed.error is not None or parsed.tree is None or not parsed.tree.body:
        raise ValueError(parsed.error or "Code submission requires executable Python")

    arguments = {} if reply_to is None else {"input_message_id": str(reply_to)}
    if maintenance_input is not None:
        if maintenance_input.edit is None:
            arguments = {"history": list(maintenance_input.entries)}
        else:
            arguments = maintenance_input.edit.model_dump(mode="json")
    command_id = _inference_submission_id(context_id, inference_id)
    code_run_id = code_run_id_forms(command_id)[0]
    message_id = derive_message_id(CommandId(str(code_run_id)), 0)
    receipt = await writer.submit(
        context_id,
        Command(
            command_id=command_id,
            name=SUBMIT_CODE_RUN,
            data=SubmitCodeRun(
                message_id=message_id,
                occurred_at=occurred_at,
                source=_SOURCE,
                provider_completion=completion.model_dump(mode="json"),
                submission=CodeRunSubmission(
                    code_run_id=code_run_id,
                    context_id=context_id,
                    canonical_code=parsed.canonical_code,
                    inputs=CodeRuntimePreparation(
                        args=PythonValueGraph(payload=dump_namespace(arguments))
                    ),
                    deadline_at=code_deadline,
                    goal_revision=goal_revision,
                    inference_origin=inference_origin,
                    maintenance_input=maintenance_input,
                    conversation_reply_to=reply_to,
                ),
            ),
        ),
        deadline=admission_deadline,
    )
    if len(receipt.message_ids) != 1 or (
        receipt.message_ids[0] not in {message_id, *message_id_forms(command_id, 0)}
    ):
        raise ValueError("Code submission returned another command's receipt")
    return CodeSubmissionReceipt(
        code_run_id=code_run_id, message_id=message_id, call_id=call.call_id
    )
