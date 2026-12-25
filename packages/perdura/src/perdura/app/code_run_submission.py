"""Translate a provider's native code call into a committed queue receipt."""

import ast
from dataclasses import dataclass
from typing import Protocol, Self

from perdura.abi.execution.canonical_code import ParseResult, parse_agent_code
from perdura.abi.execution.code_run_notify import CodeRunNotify
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import ModelCompletion, ProviderError
from perdura.app import code_tool_contract
from perdura.kernel.context.code_run_definitions import (
    CANCEL_CODE_RUN,
    END_FULL_INFERENCE,
    END_INFERENCE,
    RECORD_INFERENCE_REQUEST,
    SUBMIT_CODE_RUN,
    CancelCodeRun,
    CodeRunCancelRequested,
    CodeRunSubmitted,
    EndFullInference,
    EndInference,
    InferenceEnded,
    InferenceRequestRecorded,
    RecordInferenceRequest,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_TITLE_CHARS,
    DEFAULT_PROGRESS_REMINDER_SECONDS,
    MIN_PROGRESS_REMINDER_SECONDS,
    CodeRunId,
    CodeRunSubmission,
    ContextInferenceOrigin,
    code_run_id_forms,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.interrupted_request import OpenModelRequest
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
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("code-run-submit"),
)


DEFAULT_CODE_WAIT_SECONDS = 30.0
MAX_CODE_WAIT_SECONDS = 600.0


# The CodeRuns one code call may cancel.
MAX_CANCELLED_CODE_RUNS = 16


class CodeToolArguments(BaseModel):
    """The code tool's arguments, as a Bash tool's: a window, not a deadline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Omitted only by a call that just cancels; it then runs `None`.
    code: str | None = Field(default=None, min_length=1)
    title: str | None = Field(default=None, max_length=CODE_RUN_TITLE_CHARS)
    # How long this inference waits for the result before the CodeRun moves
    # to the background and keeps running.
    wait: float | None = Field(default=None, ge=0, le=MAX_CODE_WAIT_SECONDS)
    # No longer offered; a recorded call that set it still reads as wait=0.
    background: bool = False
    notify: CodeRunNotify | None = None
    # Seconds until the first reminder that the CodeRun is still running;
    # each next one comes after twice the previous interval. 0 turns it off.
    progress_reminder: float | None = Field(default=None, ge=0)
    # CodeRuns of this Agent to cancel before this code runs; each gets
    # CancelledError in its own tasks and the others keep running.
    cancel: tuple[CodeRunId, ...] = Field(
        default=(), max_length=MAX_CANCELLED_CODE_RUNS
    )

    @model_validator(mode="after")
    def _code_or_cancel(self) -> Self:
        if self.code is None and not self.cancel:
            raise ValueError("code is required unless cancel names CodeRuns")
        return self

    @property
    def source(self) -> str:
        return "None" if self.code is None else self.code

    @property
    def wait_seconds(self) -> float:
        if self.background:
            return 0.0
        return DEFAULT_CODE_WAIT_SECONDS if self.wait is None else self.wait

    def reminder_seconds(self, agent_default: float | None = None) -> float | None:
        """The first reminder: this call's, else the Agent's, else the Runtime's."""

        stated = self.progress_reminder
        if stated is None:
            stated = agent_default
        if stated is None:
            return DEFAULT_PROGRESS_REMINDER_SECONDS
        if stated == 0:
            return None
        return max(MIN_PROGRESS_REMINDER_SECONDS, stated)


MODEL_CANCEL_REASON = "The model cancelled this CodeRun."


class ModelAnswerRejected(ValueError):
    """An answer that cannot run. Its text is what the model is told."""


@dataclass(frozen=True)
class CodeCall:
    """The code call an answer makes: its first, with how many more it carried."""

    call_id: str
    arguments: CodeToolArguments
    canonical_code: str
    tree: ast.Module
    calls_not_run: int


_UNFINISHED_ANSWERS = {
    "length": (
        "Your answer was cut at the output limit, so nothing in it ran. Do the "
        "same work in smaller code calls."
    ),
    "max_messages": (
        "Your answer stopped at the provider's item limit, so nothing in it ran. "
        "Make one code call per answer."
    ),
    "content_filter": "The provider withheld this answer, so nothing in it ran.",
}


def require_finished_answer(completion: ModelCompletion) -> None:
    """Refuse an answer the provider did not finish, with or without a call."""

    problem = _UNFINISHED_ANSWERS.get(completion.finish_reason)
    if problem is not None:
        raise ModelAnswerRejected(problem)


def calls_not_run(completion: ModelCompletion) -> int:
    """How many calls follow the one an answer's CodeRun runs."""

    return max(0, len(completion.tool_calls) + len(completion.additional_calls) - 1)


_SCRIPT_IN_A_COMMAND_REMEDY = (
    "Do a few lines of Python in the code itself; write a longer script to a "
    "file with open() and run that file through the Shell session, not as a "
    "heredoc or an inline script body inside a command."
)


def _unreadable_code(source: str, parsed: ParseResult) -> str:
    """The syntax error, and the way out when a command holds the script.

    Such a script's own quotes end the string that carries it, so reading its
    line breaks as escapes does not make the code parse.
    """

    if parsed.unrepaired_quoted_line_breaks and ("<<" in source or "-lc" in source):
        return f"Nothing ran: {parsed.error}. {_SCRIPT_IN_A_COMMAND_REMEDY}"
    return f"Nothing ran: {parsed.error}"


def read_code_call(completion: ModelCompletion) -> CodeCall:
    """The code call an answer makes, or `ModelAnswerRejected` with its error."""

    require_finished_answer(completion)
    if completion.malformed_call is not None or not completion.tool_calls:
        raise ModelAnswerRejected(
            "The arguments of your code call are not valid JSON, so nothing ran."
        )
    call = completion.tool_calls[0]
    if call.name != code_tool_contract.CODE_TOOL_NAME:
        raise ModelAnswerRejected(
            f"There is no tool named {call.name}, so nothing ran. Call "
            f"{code_tool_contract.CODE_TOOL_NAME}."
        )
    try:
        arguments = CodeToolArguments.model_validate(call.arguments)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_url=False)
        )
        raise ModelAnswerRejected(
            f"The arguments of your code call are invalid, so nothing ran: {problems}"
        ) from error
    parsed = parse_agent_code(arguments.source)
    if parsed.error is not None:
        raise ModelAnswerRejected(_unreadable_code(arguments.source, parsed))
    if parsed.tree is None or not parsed.tree.body:
        raise ModelAnswerRejected("Nothing ran: the code holds no statement.")
    return CodeCall(
        call_id=call.call_id,
        arguments=arguments,
        canonical_code=parsed.canonical_code,
        tree=parsed.tree,
        calls_not_run=calls_not_run(completion),
    )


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
    # How long the call waits for its result; 0 for code that ends its
    # inference.
    wait_seconds: float = 0.0
    # CodeRuns the call named in `cancel` that were not running.
    not_cancelled: tuple[CodeRunId, ...] = ()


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
    """What one turn recorded: code it submitted, the end, or a request that
    did neither. A failed request has no completion."""

    completion: ModelCompletion | None
    receipt: CodeSubmissionReceipt | None
    request: InferenceRequestRecorded | None = None


def _inference_submission_id(
    context_id: ContextId, inference_id: OperationId, turn: int | None = None
) -> CommandId:
    """The one command an inference's turn commits: its end, its code call or a
    request that led to neither.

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
    # An end or a request keys its Message by the command slot; a code submission by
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
    if isinstance(fact, InferenceEnded):
        if (fact.context_id, fact.inference_id) != (context_id, inference_id):
            raise ValueError("Recorded inference end does not match the inference")
        return RecordedInference(
            completion=ModelCompletion.model_validate(fact.provider_completion),
            receipt=None,
        )
    if isinstance(fact, InferenceRequestRecorded):
        if (fact.context_id, fact.inference_origin.operation_id) != (
            context_id,
            inference_id,
        ):
            raise ValueError("Recorded model request does not match the inference")
        return RecordedInference(
            completion=None
            if fact.provider_completion is None
            else ModelCompletion.model_validate(fact.provider_completion),
            receipt=None,
            request=fact,
        )
    if (
        not isinstance(fact, CodeRunSubmitted)
        or fact.provider_completion is None
        or fact.context_id != context_id
        or fact.code_run_id not in code_run_id_forms(command_id)
    ):
        raise ValueError("Recorded code submission does not match the inference")
    completion = ModelCompletion.model_validate(fact.provider_completion)
    if not completion.tool_calls:
        raise ValueError("Recorded code submission requires its provider call")
    arguments = CodeToolArguments.model_validate(completion.tool_calls[0].arguments)
    return RecordedInference(
        completion=completion,
        receipt=CodeSubmissionReceipt(
            code_run_id=fact.code_run_id,
            message_id=message_id,
            call_id=completion.tool_calls[0].call_id,
            wait_seconds=arguments.wait_seconds
            if fact.inference_turn is not None
            else 0.0,
        ),
    )


async def record_inference_end(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    inference_id: OperationId,
    goal_revision: int,
    completion: ModelCompletion,
    inference_origin: ContextInferenceOrigin | None = None,
    requested_at: OccurredAt | None = None,
    occurred_at: OccurredAt,
    admission_deadline: LocalDeadline,
    turn: int | None = None,
) -> None:
    """End an inference whose last turn called no tool.

    Its text stays the model's own: nothing is sent to anyone.
    """
    if (
        completion.tool_calls
        or completion.malformed_call
        or completion.additional_calls
    ):
        raise ValueError("An inference end requires a tool-free completion")
    command_id = _inference_submission_id(context_id, inference_id, turn)
    message_id = derive_message_id(command_id, 0)
    receipt = await writer.submit(
        context_id,
        Command(
            command_id=command_id,
            name=END_INFERENCE,
            data=EndInference(
                message_id=message_id,
                occurred_at=occurred_at,
                source=_SOURCE,
                ended=InferenceEnded(
                    context_id=context_id,
                    inference_id=inference_id,
                    goal_revision=goal_revision,
                    inference_origin=inference_origin,
                    provider_completion=completion.model_dump(mode="json"),
                    inference_turn=turn,
                    requested_at=requested_at,
                ),
            ),
        ),
        deadline=admission_deadline,
    )
    if len(receipt.message_ids) != 1 or (
        receipt.message_ids[0] not in message_id_forms(command_id, 0)
    ):
        raise ValueError("Inference end returned another command's receipt")


async def record_inference_request(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    inference_origin: ContextInferenceOrigin,
    turn: int,
    outcome: tuple[ModelCompletion, str] | ProviderError | OpenModelRequest,
    progress_limit: int,
    requested_at: OccurredAt,
    occurred_at: OccurredAt,
    admission_deadline: LocalDeadline,
) -> None:
    """Record a model request that led to no code and no end.

    ``outcome`` is the answer with why it cannot run, the failure, or the
    request as a Host stop left it. A failure that called no provider has
    nothing to record.
    """

    if isinstance(outcome, OpenModelRequest):
        request = outcome.record(context_id)
    elif isinstance(outcome, ProviderError):
        calls = outcome.calls()
        if not calls:
            return
        request = InferenceRequestRecorded(
            context_id=context_id,
            inference_origin=inference_origin,
            inference_turn=turn,
            requested_at=requested_at,
            failure=calls[-1].code,
            calls=calls,
        )
    else:
        completion, problem = outcome
        request = InferenceRequestRecorded(
            context_id=context_id,
            inference_origin=inference_origin,
            inference_turn=turn,
            requested_at=requested_at,
            provider_completion=completion.model_dump(mode="json"),
            problem=problem,
        )
    command_id = _inference_submission_id(
        context_id, inference_origin.operation_id, turn
    )
    await writer.submit(
        context_id,
        Command(
            command_id=command_id,
            name=RECORD_INFERENCE_REQUEST,
            data=RecordInferenceRequest(
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                source=_SOURCE,
                request=request,
                progress_limit=progress_limit,
            ),
        ),
        deadline=admission_deadline,
    )


async def end_full_inference(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    inference_origin: ContextInferenceOrigin,
    conversation_anchor: MessageId | None,
    reason: str,
    progress_limited: bool,
    occurred_at: OccurredAt,
    admission_deadline: LocalDeadline,
) -> None:
    """End an inference whose context is full and ask for Maintenance.

    Its work is unfinished: the fact is the input of the inference that goes
    on with it after Maintenance.
    """

    command_id = CommandId(
        derive_intent_digest(
            "inference.end-full", str(context_id), str(inference_origin.operation_id)
        )
    )
    await writer.submit(
        context_id,
        Command(
            command_id=command_id,
            name=END_FULL_INFERENCE,
            data=EndFullInference(
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                source=_SOURCE,
                context_id=context_id,
                inference_origin=inference_origin,
                conversation_reply_to=conversation_anchor,
                reason=reason,
                progress_limited=progress_limited,
            ),
        ),
        deadline=admission_deadline,
    )


async def _cancel_code_run(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    submission_command_id: CommandId,
    code_run_id: CodeRunId,
    occurred_at: OccurredAt,
    admission_deadline: LocalDeadline,
) -> bool:
    """Commit the model's request to cancel one of its Agent's CodeRuns.

    The command is keyed by the code call that asks, so a retried call asks
    once. False when the CodeRun is not a running one of this Agent.
    """

    command_id = CommandId(
        derive_intent_digest(
            str(CANCEL_CODE_RUN), str(submission_command_id), str(code_run_id)
        )
    )
    try:
        await writer.submit(
            context_id,
            Command(
                command_id=command_id,
                name=CANCEL_CODE_RUN,
                data=CancelCodeRun(
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=occurred_at,
                    source=_SOURCE,
                    cancellation=CodeRunCancelRequested(
                        context_id=context_id,
                        code_run_id=code_run_id,
                        reason=MODEL_CANCEL_REASON,
                    ),
                ),
            ),
            deadline=admission_deadline,
        )
    except ContextCommandRefused:
        return False
    return True


async def submit_model_code(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    inference_id: OperationId,
    goal_revision: int,
    completion: ModelCompletion,
    inference_origin: ContextInferenceOrigin | None = None,
    conversation_anchor: MessageId | None = None,
    maintenance: bool = False,
    requested_at: OccurredAt | None = None,
    occurred_at: OccurredAt,
    admission_deadline: LocalDeadline,
    turn: int | None = None,
    progress_reminder: float | None = None,
) -> CodeSubmissionReceipt:
    """Acknowledge an accepted native call as soon as the Context commits it.

    Raises ``ModelAnswerRejected`` for an answer that cannot run.
    ``conversation_anchor`` is the conversation input the submitting inference
    answers; a handoff from this CodeRun is routed under it.
    ``progress_reminder`` is the Agent's own default first reminder.
    """
    call = read_code_call(completion)
    args = call.arguments
    if inference_origin is not None and inference_origin.operation_id != inference_id:
        raise ValueError("Code submission must use its originating inference identity")

    arguments: dict[str, object] = {}
    command_id = _inference_submission_id(context_id, inference_id, turn)
    code_run_id = code_run_id_forms(command_id)[0]
    not_cancelled = tuple(
        [
            cancelled
            for cancelled in args.cancel
            if not await _cancel_code_run(
                writer,
                context_id=context_id,
                submission_command_id=command_id,
                code_run_id=cancelled,
                occurred_at=occurred_at,
                admission_deadline=admission_deadline,
            )
        ]
    )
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
                requested_at=requested_at,
                submission=CodeRunSubmission(
                    code_run_id=code_run_id,
                    context_id=context_id,
                    canonical_code=call.canonical_code,
                    inputs=CodeRuntimePreparation(
                        args=PythonValueGraph(payload=dump_namespace(arguments))
                    ),
                    goal_revision=goal_revision,
                    title=args.title,
                    notify=args.notify,
                    progress_reminder_seconds=args.reminder_seconds(progress_reminder),
                    write_names=top_level_write_names(call.tree),
                    inference_turn=turn,
                    inference_origin=inference_origin,
                    maintenance=maintenance,
                    conversation_reply_to=conversation_anchor,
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
        wait_seconds=args.wait_seconds if turn is not None else 0.0,
        not_cancelled=not_cancelled,
    )
