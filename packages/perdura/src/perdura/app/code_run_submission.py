"""Translate a provider's native code call into a committed queue receipt."""

import ast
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
    CODE_RUN_TITLE_CHARS,
    DEFAULT_PROGRESS_REMINDER_SECONDS,
    MIN_PROGRESS_REMINDER_SECONDS,
    CodeRunId,
    CodeRunNotify,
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


DEFAULT_CODE_WAIT_SECONDS = 30.0
MAX_CODE_WAIT_SECONDS = 600.0


class CodeToolArguments(BaseModel):
    """The code tool's arguments, as a Bash tool's: a window, not a deadline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str = Field(min_length=1)
    title: str | None = Field(default=None, max_length=CODE_RUN_TITLE_CHARS)
    # How long this inference waits for the result before the CodeRun moves
    # to the background and keeps running.
    wait: float | None = Field(default=None, ge=0, le=MAX_CODE_WAIT_SECONDS)
    background: bool = False
    notify: CodeRunNotify | None = None
    # Seconds until the first reminder that the CodeRun is still running;
    # each next one comes after twice the previous interval. 0 turns it off.
    progress_reminder: float | None = Field(default=None, ge=0)

    @property
    def wait_seconds(self) -> float:
        if self.background:
            return 0.0
        return DEFAULT_CODE_WAIT_SECONDS if self.wait is None else self.wait

    @property
    def reminder_seconds(self) -> float | None:
        if self.progress_reminder is None:
            return DEFAULT_PROGRESS_REMINDER_SECONDS
        if self.progress_reminder == 0:
            return None
        return max(MIN_PROGRESS_REMINDER_SECONDS, self.progress_reminder)


def top_level_write_names(tree: ast.Module) -> tuple[str, ...]:
    """The global names one program may bind, in source order.

    Function and class bodies are skipped: their names are local. A comprehension
    binds nothing outside itself.
    """

    names: dict[str, None] = {}

    def bind(target: ast.AST) -> None:
        for node in ast.walk(target):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.setdefault(node.id, None)
            elif isinstance(node, ast.Starred):
                continue

    def visit(statements: list[ast.stmt]) -> None:
        for statement in statements:
            match statement:
                case ast.Assign(targets=targets):
                    for target in targets:
                        bind(target)
                case ast.AnnAssign(target=target) | ast.AugAssign(target=target):
                    bind(target)
                case (
                    ast.FunctionDef(name=name)
                    | ast.AsyncFunctionDef(name=name)
                    | ast.ClassDef(name=name)
                ):
                    names.setdefault(name, None)
                case ast.Import(names=aliases) | ast.ImportFrom(names=aliases):
                    for alias in aliases:
                        if alias.name != "*":
                            bound = alias.asname or alias.name.split(".")[0]
                            names.setdefault(bound, None)
                case ast.For(target=target) | ast.AsyncFor(target=target):
                    bind(target)
                    visit(statement.body)
                    visit(statement.orelse)
                case ast.With(items=items) | ast.AsyncWith(items=items):
                    for item in items:
                        if item.optional_vars is not None:
                            bind(item.optional_vars)
                    visit(statement.body)
                case ast.If() | ast.While():
                    visit(statement.body)
                    visit(statement.orelse)
                case ast.Try() | ast.TryStar():
                    visit(statement.body)
                    for handler in statement.handlers:
                        if handler.name:
                            names.setdefault(handler.name, None)
                        visit(handler.body)
                    visit(statement.orelse)
                    visit(statement.finalbody)
                case ast.Global(names=declared):
                    for name in declared:
                        names.setdefault(name, None)
                case _:
                    pass
            for node in ast.walk(statement):
                if isinstance(node, ast.NamedExpr) and isinstance(
                    node.target, ast.Name
                ):
                    names.setdefault(node.target.id, None)

    visit(tree.body)
    return tuple(names)


class CodeSubmissionReceipt(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    message_id: MessageId
    call_id: str
    awaited_inline: bool = False
    wait_seconds: float = 0.0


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
    context_id: ContextId, inference_id: OperationId, turn: int | None = None
) -> CommandId:
    """The one command an inference's turn commits: its reply or its code call.

    Turn 0 keeps the identity every single-turn inference used.
    """

    if not turn:
        return CommandId(
            derive_intent_digest("code-run.submit", str(context_id), str(inference_id))
        )
    return CommandId(
        derive_intent_digest(
            "code-run.submit", str(context_id), str(inference_id), str(turn)
        )
    )


async def read_model_inference(
    reader: CodeSubmissionReader,
    *,
    context_id: ContextId,
    inference_id: OperationId,
    turn: int | None = None,
) -> RecordedInference | None:
    command_id = _inference_submission_id(context_id, inference_id, turn)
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
    arguments = CodeToolArguments.model_validate(completion.tool_calls[0].arguments)
    return RecordedInference(
        completion=completion,
        receipt=CodeSubmissionReceipt(
            code_run_id=fact.code_run_id,
            message_id=message_id,
            call_id=completion.tool_calls[0].call_id,
            awaited_inline=fact.awaited_inline,
            wait_seconds=arguments.wait_seconds if fact.awaited_inline else 0.0,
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
    turn: int | None = None,
) -> None:
    if (
        completion.tool_calls
        or completion.malformed_call
        or completion.additional_calls
    ):
        raise ValueError("A reply record requires a tool-free completion")
    command_id = _inference_submission_id(context_id, inference_id, turn)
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
    admission_deadline: LocalDeadline,
    turn: int | None = None,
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
    args = CodeToolArguments.model_validate(call.arguments)
    parsed = parse_agent_code(args.code)
    if parsed.error is not None or parsed.tree is None or not parsed.tree.body:
        raise ValueError(parsed.error or "Code submission requires executable Python")

    arguments = {} if reply_to is None else {"input_message_id": str(reply_to)}
    if maintenance_input is not None:
        if maintenance_input.edit is None:
            arguments = {"history": list(maintenance_input.entries)}
        else:
            arguments = maintenance_input.edit.model_dump(mode="json")
    command_id = _inference_submission_id(context_id, inference_id, turn)
    code_run_id = code_run_id_forms(command_id)[0]
    awaited_inline = turn is not None and args.wait_seconds > 0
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
                    goal_revision=goal_revision,
                    title=args.title,
                    notify=args.notify,
                    progress_reminder_seconds=args.reminder_seconds,
                    write_names=top_level_write_names(parsed.tree),
                    awaited_inline=awaited_inline,
                    inference_turn=turn,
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
        code_run_id=code_run_id,
        message_id=message_id,
        call_id=call.call_id,
        awaited_inline=awaited_inline,
        wait_seconds=args.wait_seconds if awaited_inline else 0.0,
    )
