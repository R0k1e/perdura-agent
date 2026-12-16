"""Translate a provider's native code call into a committed queue receipt."""

from typing import Protocol

from perdura.abi.execution.canonical_code import parse_agent_code
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.context.code_run_definitions import SUBMIT_CODE_RUN, SubmitCodeRun
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunSubmission
from perdura.kernel.execution.namespace_generation import dump_namespace
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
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


async def submit_model_code(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    inference_id: OperationId,
    permission_goal_epoch: int,
    completion: ModelCompletion,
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
    call = completion.tool_calls[0]
    if call.name != CODE_TOOL_NAME:
        raise ValueError("Expected the code submission tool")
    args = _CodeArguments.model_validate(call.arguments)
    parsed = parse_agent_code(args.code)
    if parsed.error is not None or parsed.tree is None or not parsed.tree.body:
        raise ValueError(parsed.error or "Code submission requires executable Python")

    identity = derive_intent_digest(
        "code-run.submit", str(context_id), str(inference_id), call.call_id
    )
    command_id = CommandId(identity)
    code_run_id = CodeRunId(identity)
    message_id = derive_message_id(command_id, 0)
    receipt = await writer.submit(
        context_id,
        Command(
            command_id=command_id,
            name=SUBMIT_CODE_RUN,
            data=SubmitCodeRun(
                message_id=message_id,
                occurred_at=occurred_at,
                source=_SOURCE,
                submission=CodeRunSubmission(
                    code_run_id=code_run_id,
                    context_id=context_id,
                    canonical_code=parsed.canonical_code,
                    inputs=CodeRuntimePreparation(
                        args=PythonValueGraph(payload=dump_namespace({}))
                    ),
                    deadline_at=code_deadline,
                    permission_goal_epoch=permission_goal_epoch,
                ),
            ),
        ),
        deadline=admission_deadline,
    )
    if receipt.message_ids != (message_id,):
        raise ValueError("Code submission returned another command's receipt")
    return CodeSubmissionReceipt(
        code_run_id=code_run_id, message_id=message_id, call_id=call.call_id
    )
