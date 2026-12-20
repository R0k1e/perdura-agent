"""Real uncommitted Step-decision effects behind one narrow provider port."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

import anyio
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.media_delivery import MEDIA_HISTORY_KEY
from perdura.abi.plugin.ownership import ContributionOwnerChain
from perdura.abi.plugin.provider import (
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    PROMPT_SESSION_ID_KEY,
    LLMMessage,
    ModelCompletion,
    NativeToolChoicePolicy,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    derive_prompt_session_id,
)
from perdura.abi.plugin.upstream_error import UPSTREAM_ERROR_KEY, UpstreamErrorText
from perdura.app.code_run_submission import (
    CODE_TOOL_NAME,
    CodeSubmissionReader,
    CodeSubmissionReceipt,
    CodeSubmissionWriter,
    ModelAnswerRejected,
    RecordedInference,
    calls_not_run,
    end_full_inference,
    read_model_inference,
    record_inference_end,
    record_inference_request,
    require_finished_answer,
    submit_model_code,
)
from perdura.app.code_tool_loop import (
    CodeRunStateAccess,
    answer_messages,
    await_code_result,
    code_run_name_collisions,
    render_code_tool_result,
    render_rejected_answer,
)
from perdura.app.recorded_step_decision import UncommittedStepInputProvider
from perdura.infra.runtime.execution.output_limit_code import (
    salvage_output_limit_code,
)
from perdura.infra.runtime.inference.retry import _inference_deadline_error
from perdura.kernel.agent.llm_registry import LLMRegistryPort
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    AgentProviderMessage,
    AgentProviderRole,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_provider_message import (
    replayed_call_text,
    required_reasoning,
)
from perdura.kernel.execution.committed_step_executor import CommittedStepExecution
from perdura.kernel.execution.media_history import media_history
from perdura.kernel.execution.models import ModelRequestFailure
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.execution.step_decision import (
    EXECUTE_PYTHON_TOOL_NAME,
    StepCompletionShape,
    classify_step_completion,
)
from perdura.kernel.execution.step_sentences import (
    StepSentence,
    provider_failure_class_sentence,
    provider_failure_statement,
    step_sentence,
)
from perdura.kernel.run.failure import InferenceRequestFailed
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from returns.result import Failure, Result, Success

OUTPUT_LIMIT_RESPONSE_SHAPE = "output_limit"
OUTPUT_LIMIT_CODE_KEY = "salvaged_code"
ITEM_CEILING_RESPONSE_SHAPE = "output_item_ceiling"
ITEM_CEILING_TEXT_KEY = "completed_items"


_REJECTED_CONTENT_EXCERPT_CHARACTERS = 1024

_EXECUTE_PYTHON_TOOL_DESCRIPTION = (
    "Execute the Python body for this Step. Put the complete executable body in code."
)


def _python_tool(*, name: str, description: str) -> dict[str, object]:
    """Return the provider-neutral Python tool schema."""

    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The complete executable Python body.",
                }
            },
            "required": ["code"],
            "additionalProperties": False,
        },
        "strict": True,
    }


CODE_TOOL_MAX_TURNS = 64
_REFUSED_FOR_SIZE = "the model provider refused the request for its size"


def _code_tool() -> dict[str, object]:
    """The code tool: run Python like a shell command, inside a wait window."""

    return {
        "type": "function",
        "name": CODE_TOOL_NAME,
        "description": (
            "Run Python in this Agent's resident interpreter. CodeRuns run "
            "concurrently and share one global namespace; top-level await "
            "works and the last expression is the result. The call waits up "
            "to `wait` seconds (default 30) for the result; a CodeRun still "
            "running then continues in the background, uninterrupted, and "
            "its result arrives later as a new input."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "The complete executable Python body.",
                },
                "title": {
                    "type": "string",
                    "description": "A short name for this CodeRun.",
                },
                "wait": {
                    "type": "number",
                    "description": "Seconds to wait for the result inline (0-600).",
                },
                "background": {
                    "type": "boolean",
                    "description": "Return at once and run in the background.",
                },
                "notify": {
                    "type": "string",
                    "enum": ["always", "on_failure", "never"],
                    "description": "When a background result becomes a new input.",
                },
                "progress_reminder": {
                    "type": "number",
                    "description": (
                        "Seconds until the first still-running reminder; each "
                        "next one doubles. 0 turns reminders off."
                    ),
                },
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    }


def step_tool_request_kwargs() -> dict[str, object]:
    """The tool and tool-choice request kwargs every Step decision sends.

    A model test sends these too, so it is refused exactly where a Step is.
    """

    return {
        "tools": [
            _python_tool(
                name=EXECUTE_PYTHON_TOOL_NAME,
                description=_EXECUTE_PYTHON_TOOL_DESCRIPTION,
            )
        ],
        NATIVE_TOOL_CHOICE_POLICY_KEY: NativeToolChoicePolicy.REQUIRED_SINGLE,
    }


def _llm_message_content(
    content: str | tuple[JsonObject, ...],
) -> str | list[dict[str, object]]:
    """Cross an Agent Provider message's content into the `LLMMessage` shape.

    `LLMMessage.content` is declared `str | list[dict[str, object]]`; a
    media-bearing `AgentProviderMessage.content` is a `tuple[JsonObject, ...]`,
    so this flattens the container to `list` and normalizes each block to the
    declared key/value types, without touching a single block's shape. Every
    provider adapter's own block-by-block assembly is unchanged by this
    crossing.
    """

    if isinstance(content, str):
        return content
    return [{str(key): value for key, value in block.items()} for block in content]


def _to_llm_message(message: AgentProviderMessage) -> LLMMessage:
    """Cross one rendered `AgentProviderMessage` into the `LLMMessage` ABI shape.

    `reasoning_continuity` is threaded through unchanged when the message
    carries one; `LLMMessage` is `total=False`, so a message with none simply
    omits the key rather than carrying an explicit `None`. A replayed call
    crosses in the OpenAI-chat shape every adapter reads, and a call result
    crosses with the id of the call it answers.
    """

    llm_message = LLMMessage(
        role=message.role.value,
        content=_llm_message_content(message.content),
    )
    if message.reasoning_continuity is not None:
        llm_message["reasoning_continuity"] = message.reasoning_continuity
    if message.tool_calls:
        llm_message["tool_calls"] = [
            {
                "id": call.call_id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": replayed_call_text(call),
                },
            }
            for call in message.tool_calls
        ]
    if message.tool_call_id is not None:
        llm_message["tool_call_id"] = message.tool_call_id
    return llm_message


class StepLlmPort(Protocol):
    async def prepare(self, model_id: str) -> None: ...

    async def complete(
        self,
        *,
        deadline: LocalDeadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
        appended_messages: tuple[AgentProviderMessage, ...] = (),
    ) -> Result[ModelCompletion, ProviderError]: ...


def _snapshot_request_kwargs(
    snapshot: AgentPromptSnapshot,
    *,
    context_id: ContextId,
    model_id: str,
    tool_options: dict[str, object],
) -> dict[str, object]:
    request_kwargs = dict(tool_options)
    if (prefix := agent_prompt_cache_prefix(snapshot)) is not None:
        request_kwargs["prompt_cache_directive"] = prefix.directive
    request_kwargs[PROMPT_SESSION_ID_KEY] = derive_prompt_session_id(
        context_id=context_id, model_id=model_id
    )
    if (
        settled_media := media_history(snapshot.retained_turns, model=model_id)
    ) is not None:
        request_kwargs[MEDIA_HISTORY_KEY] = settled_media
    return request_kwargs


def _sent_chars(messages: tuple[AgentProviderMessage, ...]) -> int:
    """The characters messages add to a request: their text and call arguments."""

    return sum(
        (
            len(message.content)
            if isinstance(message.content, str)
            else sum(len(str(block.get("text", ""))) for block in message.content)
        )
        + sum(len(replayed_call_text(call)) for call in message.tool_calls)
        for message in messages
    )


@dataclass(frozen=True)
class CodeInferenceCompletion:
    """The answer an inference ended with; none when its context was full."""

    completion: ModelCompletion | None
    receipt: CodeSubmissionReceipt | None


@dataclass(frozen=True)
class RegistryCodeInference:
    """One Context-bound inference: a tool loop that ends on a turn without a call.

    Each turn either calls the code tool or, calling none, ends the
    inference; the text of that turn is the model's own and reaches nobody. A
    code call commits a CodeRun and waits for it inside the call's window; the result, or the note that it runs on in the background, is the
    tool result of the next turn. An answer that cannot run is told why the
    same way. Every turn is committed under its own identity, a rejected
    answer and a failed request included, so a Host that restarts the
    inference replays the turns it already took.

    The conversation of one inference only grows. Once it no longer fits the
    context budget, or the provider refuses it for its size, the inference
    ends as full and the work goes on in another one after Maintenance.
    """

    registry: LLMRegistryPort
    context_id: ContextId
    chain: ContributionOwnerChain
    writer: CodeSubmissionWriter
    reader: CodeSubmissionReader
    clock: Callable[[], OccurredAt]
    retry: RetryConfig = field(default_factory=RetryConfig)
    # Reads the CodeRun queue for the tool window; absent, a code call ends
    # the inference.
    state_access: CodeRunStateAccess | None = None
    max_turns: int = CODE_TOOL_MAX_TURNS

    async def complete(
        self,
        *,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        inference_id: OperationId,
        goal_revision: int,
        deadline: Callable[[], LocalDeadline],
        admission_deadline: Callable[[], LocalDeadline],
        conversation_anchor: MessageId | None = None,
        inference_origin: ContextInferenceOrigin | None = None,
        maintenance: bool = False,
        budget_chars: int | None = None,
        progress_limit: int = 5,
        continues: bool = False,
    ) -> Result[CodeInferenceCompletion, ProviderError]:
        looping = self.state_access is not None
        messages = [_to_llm_message(message) for message in snapshot.provider_messages]
        # Maintenance is what a full context waits for, so it never waits itself.
        full_origin = None if maintenance or not looping else inference_origin
        # A prompt already over budget gains nothing from starting again.
        sent_chars = _sent_chars(snapshot.provider_messages)
        if budget_chars is not None and sent_chars > budget_chars:
            budget_chars = None
        code_tool = _code_tool()
        service = None
        tools_open = True
        turn = 0
        while True:
            turn_key = turn if looping else None
            offered = tools_open and turn < self.max_turns
            recorded = await read_model_inference(
                self.reader,
                context_id=self.context_id,
                inference_id=inference_id,
                turn=turn_key,
            )
            if recorded is None:
                if turn and inference_origin is not None and self.state_access:
                    current = await self.state_access.current(self.context_id)
                    if (
                        current.run(inference_origin.run_id).phase
                        is not RunPhase.QUEUED
                    ):
                        # Cancelled or paused while a CodeRun ran: the result
                        # reaches the model as an Inbox input instead.
                        raise InferenceRunEnded(inference_origin.run_id)
                if (
                    turn
                    and full_origin is not None
                    and budget_chars is not None
                    and sent_chars > budget_chars
                ):
                    return await self._end_full(
                        full_origin,
                        conversation_anchor,
                        "the inference's results no longer fit",
                        admission_deadline(),
                    )
                if service is None:
                    service = self.registry.get(model_id, chain=self.chain)
                requested_at = self.clock()
                result = await service.complete(
                    messages,
                    deadline=deadline(),
                    stream_idle_timeout_seconds=self.retry.stream_idle_timeout_seconds,
                    model_name=model_id,
                    request_kwargs=_snapshot_request_kwargs(
                        snapshot,
                        context_id=self.context_id,
                        model_id=model_id,
                        tool_options={"tools": [code_tool]} if offered else {},
                    ),
                    context_id=self.context_id,
                )
                outcome: tuple[ModelCompletion, str] | ProviderError
                refused: ContextCommandRefused | None = None
                if isinstance(result, Failure):
                    outcome = result.failure()
                else:
                    completion = result.unwrap()
                    try:
                        receipt = await self._commit_answer(
                            completion,
                            offered=offered,
                            inference_id=inference_id,
                            goal_revision=goal_revision,
                            inference_origin=inference_origin,
                            maintenance=maintenance,
                            conversation_anchor=conversation_anchor,
                            requested_at=requested_at,
                            admission_deadline=admission_deadline(),
                            turn=turn_key,
                        )
                        recorded = RecordedInference(completion, receipt)
                    except ModelAnswerRejected as rejected:
                        if not looping or inference_origin is None:
                            raise
                        outcome = (completion, str(rejected))
                    except ContextCommandRefused as error:
                        # The execution ended while the provider answered: the
                        # answer changes nothing, and its cost is still recorded.
                        refused = error
                        outcome = (completion, str(error))
                if recorded is None:
                    if looping and inference_origin is not None:
                        await record_inference_request(
                            self.writer,
                            context_id=self.context_id,
                            inference_origin=inference_origin,
                            turn=turn,
                            outcome=outcome,
                            progress_limit=progress_limit,
                            requested_at=requested_at,
                            occurred_at=self.clock(),
                            admission_deadline=admission_deadline(),
                        )
                    if refused is not None:
                        raise refused
                    if isinstance(outcome, ProviderError):
                        if (
                            full_origin is not None
                            and outcome.calls()
                            and _ran_full(outcome.code, continues=continues, turn=turn)
                        ):
                            return await self._end_full(
                                full_origin,
                                conversation_anchor,
                                _REFUSED_FOR_SIZE,
                                admission_deadline(),
                            )
                        return Failure(outcome)
                    recorded = await read_model_inference(
                        self.reader,
                        context_id=self.context_id,
                        inference_id=inference_id,
                        turn=turn_key,
                    )
                    if recorded is None:
                        raise ValueError("A model request was not recorded")
            if recorded.request is not None:
                request = recorded.request
                if request.failure is not None:
                    if full_origin is not None and _ran_full(
                        request.failure, continues=continues, turn=turn
                    ):
                        return await self._end_full(
                            full_origin,
                            conversation_anchor,
                            _REFUSED_FOR_SIZE,
                            admission_deadline(),
                        )
                elif recorded.completion is not None:
                    if not offered:
                        raise _answer_after_close(limited=not tools_open)
                    tools_open = not request.progress_limited
                    told = answer_messages(
                        recorded.completion,
                        render_rejected_answer(
                            request.problem or "", closed=not tools_open
                        ),
                    )
                    messages.extend(_to_llm_message(message) for message in told)
                    sent_chars += _sent_chars(told)
                turn += 1
                continue
            completion, receipt = recorded.completion, recorded.receipt
            if (
                receipt is None
                or completion is None
                or not looping
                or self.state_access is None
            ):
                return Success(
                    CodeInferenceCompletion(completion=completion, receipt=receipt)
                )
            settlement = await await_code_result(
                self.state_access,
                self.writer,
                context_id=self.context_id,
                receipt=receipt,
                occurred_at=self.clock(),
                admission_deadline=admission_deadline(),
            )
            collisions = await code_run_name_collisions(
                self.state_access, self.context_id, receipt
            )
            told = answer_messages(
                completion,
                render_code_tool_result(
                    receipt, settlement, collisions, calls_not_run(completion)
                ),
            )
            messages.extend(_to_llm_message(message) for message in told)
            sent_chars += _sent_chars(told)
            if settlement is not None and settlement.progress_limited:
                tools_open = False
            turn += 1

    async def _commit_answer(
        self,
        completion: ModelCompletion,
        *,
        offered: bool,
        inference_id: OperationId,
        goal_revision: int,
        inference_origin: ContextInferenceOrigin | None,
        maintenance: bool,
        conversation_anchor: MessageId | None,
        requested_at: OccurredAt,
        admission_deadline: LocalDeadline,
        turn: int | None,
    ) -> CodeSubmissionReceipt | None:
        """Commit the answer's code, or the end of an inference that calls none."""

        calls = bool(completion.tool_calls) or completion.malformed_call is not None
        if offered:
            require_finished_answer(completion)
        elif calls:
            raise ModelAnswerRejected("The code tool is closed, so nothing ran.")
        if calls:
            return await submit_model_code(
                self.writer,
                context_id=self.context_id,
                inference_id=inference_id,
                goal_revision=goal_revision,
                completion=completion,
                inference_origin=inference_origin,
                maintenance=maintenance,
                conversation_anchor=conversation_anchor,
                requested_at=requested_at,
                occurred_at=self.clock(),
                admission_deadline=admission_deadline,
                turn=turn,
            )
        await record_inference_end(
            self.writer,
            context_id=self.context_id,
            inference_id=inference_id,
            goal_revision=goal_revision,
            completion=completion,
            inference_origin=inference_origin,
            requested_at=requested_at,
            occurred_at=self.clock(),
            admission_deadline=admission_deadline,
            turn=turn,
        )
        return None

    async def _end_full(
        self,
        origin: ContextInferenceOrigin,
        conversation_anchor: MessageId | None,
        reason: str,
        admission_deadline: LocalDeadline,
    ) -> Result[CodeInferenceCompletion, ProviderError]:
        await end_full_inference(
            self.writer,
            context_id=self.context_id,
            inference_origin=origin,
            conversation_anchor=conversation_anchor,
            reason=reason,
            occurred_at=self.clock(),
            admission_deadline=admission_deadline,
        )
        return Success(CodeInferenceCompletion(completion=None, receipt=None))


def _ran_full(code: ProviderErrorCode, *, continues: bool, turn: int) -> bool:
    """Whether a failed request ends its inference as full.

    A continued inference refused at its first request has had its
    Maintenance: the refusal is then its failure.
    """

    return code is ProviderErrorCode.CONTEXT_OVERFLOW and (turn > 0 or not continues)


def _answer_after_close(*, limited: bool) -> InferenceRequestFailed:
    """The failure of an inference that still calls the code tool once closed."""

    summary = (
        "No progress in consecutive CodeRuns and answers, and the model went on "
        "calling the code tool after it was closed"
        if limited
        else "The model went on calling the code tool after its last turn"
    )
    return InferenceRequestFailed(
        summary,
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
        ),
        model_failure=None,
        limit=RunLimit.NO_PROGRESS if limited else None,
    )


class InferenceRunEnded(Exception):
    """The Run an inference answers ended before its next turn."""

    def __init__(self, run_id: RunId) -> None:
        super().__init__(f"The Run ended before the inference's next turn: {run_id}")
        self.run_id = run_id


class RegistryStepLlm:
    """Bind inference to one exact Run and its selected provider owner chain."""

    def __init__(
        self,
        registry: LLMRegistryPort,
        *,
        context_id: ContextId,
        run_id: RunId,
        chain: ContributionOwnerChain,
        retry: RetryConfig | None = None,
    ) -> None:
        self._registry = registry
        self._context_id = context_id
        self._run_id = run_id
        self._chain = chain
        # RetryConfig is the sole configured source of stream_idle_timeout_seconds;
        # this port
        # has no other live config to read it from, so its caller supplies the
        # same RetryConfig the instance resolves elsewhere.
        self._retry = retry if retry is not None else RetryConfig()

    async def prepare(self, model_id: str) -> None:
        await self._registry.prepare(model_id, chain=self._chain)

    async def complete(
        self,
        *,
        deadline: LocalDeadline,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        context_id: ContextId,
        run_id: RunId,
        step_id: StepId,
        appended_messages: tuple[AgentProviderMessage, ...] = (),
    ) -> Result[ModelCompletion, ProviderError]:
        if (context_id, run_id) != (self._context_id, self._run_id):
            raise ValueError("Step inference belongs to another Context or Run")
        service = self._registry.get(model_id, chain=self._chain)
        request_kwargs = _snapshot_request_kwargs(
            snapshot,
            context_id=context_id,
            model_id=model_id,
            tool_options=step_tool_request_kwargs(),
        )
        messages = [_to_llm_message(message) for message in snapshot.provider_messages]
        if appended_messages:
            messages.extend(_to_llm_message(message) for message in appended_messages)
        return await service.complete(
            messages,
            deadline=deadline,
            stream_idle_timeout_seconds=self._retry.stream_idle_timeout_seconds,
            model_name=model_id,
            request_kwargs=request_kwargs,
            context_id=context_id,
            run_id=run_id,
            step_id=step_id,
        )


class LiveStepInputProvider(UncommittedStepInputProvider):
    """Perform one Step's completion with at most two format corrections."""

    def __init__(self, *, llm: StepLlmPort) -> None:
        self._llm = llm

    async def prepare(self, execution: CommittedStepExecution) -> None:
        model_id = execution.run.driver.model_id or execution.settings.default_model_id
        if model_id is not None:
            await self._llm.prepare(model_id)

    async def produce(
        self,
        execution: CommittedStepExecution,
        snapshot: AgentPromptSnapshot,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, SyscallError]:
        driver = execution.run.driver
        return await self._produce_llm(execution, driver, snapshot, deadline)

    async def _produce_llm(
        self,
        execution: CommittedStepExecution,
        driver: LlmDriverSpec,
        snapshot: AgentPromptSnapshot,
        deadline: LocalDeadline,
    ) -> Result[ModelCompletion, SyscallError]:
        model_id = execution.run.effective_model_id
        if model_id is None:
            return Failure(
                SyscallError(
                    category=SyscallErrorCategory.VALIDATION,
                    code=SyscallErrorCode("model_not_selected"),
                    developer=DeveloperDiagnostic(
                        summary="Step input resolution failed"
                    ),
                    agent_sentence=stated_text_sentence(
                        None,
                        "Step input resolution failed",
                        FailureClause.DID_NOT_COMPLETE,
                        subject="This call",
                    ),
                    details={
                        "location": "LiveStepInputProvider._produce_llm",
                        "context_id": str(execution.run.invocation.context_id),
                        "run_id": str(execution.run.invocation.run_id),
                    },
                )
            )
        context_id = execution.run.invocation.context_id
        run_id = execution.run.invocation.run_id
        step_id = execution.step_id
        # Omitted when empty: a port that only declares the original parameters
        # still serves a decision that does not continue.
        appended: tuple[AgentProviderMessage, ...] = ()
        carried: tuple[ProviderAttempt, ...] = ()
        for correction in range(3):
            if appended:
                result = await self._llm.complete(
                    deadline=deadline,
                    model_id=model_id,
                    snapshot=snapshot,
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    appended_messages=appended,
                )
            else:
                result = await self._llm.complete(
                    deadline=deadline,
                    model_id=model_id,
                    snapshot=snapshot,
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                )
            if isinstance(result, Failure):
                error = result.failure()
                if carried:
                    error = error.model_copy(
                        update={"prior_attempts": (*carried, *error.prior_attempts)}
                    )
                return Failure(_provider_error(error, model_id=model_id))
            completion = _with_carried_attempts(result.unwrap(), carried)
            shape = classify_step_completion(completion, mode=execution.mode)
            if shape is StepCompletionShape.CUT_AT_LIMIT:
                return Failure(
                    _provider_error(
                        _output_limit_error(
                            model_id=model_id, completion=completion, shape=shape
                        ),
                        model_id=model_id,
                    )
                )
            if shape in {
                StepCompletionShape.EXECUTE,
                StepCompletionShape.EXECUTE_FIRST_OF_MANY,
            }:
                return Success(completion)
            if (
                shape is StepCompletionShape.FILTERED
                or execution.mode is not StepMode.NORMAL
                or correction == 2
            ):
                return Failure(
                    _provider_error(
                        _missing_required_native_tool_error(
                            model_id=model_id,
                            completion=completion,
                            shape=shape,
                            exhausted=execution.mode is StepMode.NORMAL
                            and correction == 2,
                        ),
                        model_id=model_id,
                        compression_missing_call=(
                            execution.mode is StepMode.COMPRESSION
                            and shape is StepCompletionShape.NO_CALL
                            and completion.item_counts is None
                        ),
                    )
                )
            if deadline.remaining_seconds(anyio.current_time()) <= 0.0:
                return Failure(
                    _provider_error(
                        _inference_deadline_error(
                            model_name=model_id,
                            attempt=1,
                            reason="before_attempt",
                            prior_attempts=_carried_attempts(completion),
                        ),
                        model_id=model_id,
                    )
                )
            appended = (*appended, *_continuation_messages(completion))
            carried = _carried_attempts(completion)
        raise RuntimeError("Step correction bound did not settle")


def _continuation_messages(
    completion: ModelCompletion,
) -> tuple[AgentProviderMessage, ...]:
    shape = classify_step_completion(completion, mode=StepMode.NORMAL)
    return (
        AgentProviderMessage(
            role=AgentProviderRole.ASSISTANT,
            content=completion.content,
            reasoning_continuity=required_reasoning(completion),
        ),
        AgentProviderMessage(
            role=AgentProviderRole.USER,
            content=step_sentence(
                StepSentence.MALFORMED
                if shape is StepCompletionShape.MALFORMED_CALL
                else StepSentence.NO_CALL_CORRECTION
            ),
        ),
    )


def _with_carried_attempts(
    completion: ModelCompletion,
    carried: tuple[ProviderAttempt, ...],
) -> ModelCompletion:
    if not carried:
        return completion
    return completion.model_copy(
        update={"prior_attempts": (*carried, *completion.prior_attempts)}
    )


def _carried_attempts(completion: ModelCompletion) -> tuple[ProviderAttempt, ...]:
    """Earlier billed calls, then this completion, without summing its usage.

    `completion.usage` stays this call's own measurement. Prompt size reads
    that field. A null component stays null; `total_usage` is what adds the
    numeric fields later.
    """

    return (
        *completion.prior_attempts,
        ProviderAttempt(
            code=ProviderErrorCode.INVALID_RESPONSE,
            usage=completion.usage.measured,
            cause=classify_step_completion(completion, mode=StepMode.NORMAL).value,
        ),
    )


def _missing_required_native_tool_error(
    *,
    model_id: str,
    completion: ModelCompletion,
    shape: StepCompletionShape,
    exhausted: bool,
) -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.RESPONSE,
        code=ProviderErrorCode.INVALID_RESPONSE,
        summary="Model completion omitted the required native execute_python call",
        location="LiveStepInputProvider._produce_llm",
        context={
            "model": model_id,
            "completion_shape": shape.value,
            "output_item_counts": None
            if completion.item_counts is None
            else completion.item_counts.model_dump(mode="json"),
            "response_shape": ITEM_CEILING_RESPONSE_SHAPE
            if completion.item_counts is not None
            else shape.value,
            ITEM_CEILING_TEXT_KEY: completion.content
            if completion.item_counts is not None
            else "",
            "correction_exhausted": exhausted,
            "content_characters": len(completion.content),
            "content_excerpt": completion.content[
                :_REJECTED_CONTENT_EXCERPT_CHARACTERS
            ],
            "tool_call_count": len(completion.tool_calls),
        },
        # The provider billed the completion this rejects.
        usage=completion.usage,
        prior_attempts=completion.prior_attempts,
    )


def _output_limit_error(
    *, model_id: str, completion: ModelCompletion, shape: StepCompletionShape
) -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.RESPONSE,
        code=ProviderErrorCode.INVALID_RESPONSE,
        summary="Model reply stopped at the output limit",
        location="LiveStepInputProvider._produce_llm",
        context={
            "model": model_id,
            "completion_shape": shape.value,
            "response_shape": OUTPUT_LIMIT_RESPONSE_SHAPE,
            OUTPUT_LIMIT_CODE_KEY: salvage_output_limit_code(completion),
        },
        usage=completion.usage,
        prior_attempts=completion.prior_attempts,
    )


def is_output_limit_stop(error: SyscallError) -> bool:
    """Whether a recorded decision failure is an output-limit completion."""

    details = error.details
    return (
        error.code == ProviderErrorCode.INVALID_RESPONSE.value
        and isinstance(details, dict)
        and details.get("completion_shape") == StepCompletionShape.CUT_AT_LIMIT.value
    )


def is_item_ceiling_stop(error: SyscallError) -> bool:
    """Whether a recorded decision failure is an output-item-ceiling completion."""

    details = error.details
    return (
        error.code == ProviderErrorCode.INVALID_RESPONSE.value
        and isinstance(details, dict)
        and details.get("completion_shape") == StepCompletionShape.NO_CALL.value
        and isinstance(details.get("output_item_counts"), dict)
    )


def is_missing_native_tool_call(error: SyscallError) -> bool:
    """Whether a recorded decision failure is a completion with no native call."""

    details = error.details
    return (
        error.code == ProviderErrorCode.INVALID_RESPONSE.value
        and isinstance(details, dict)
        and details.get("completion_shape")
        in {
            StepCompletionShape.NO_CALL.value,
            StepCompletionShape.MALFORMED_CALL.value,
            StepCompletionShape.FILTERED.value,
        }
    )


def recorded_model_request_failure(error: SyscallError) -> ModelRequestFailure | None:
    """The typed model-request failure a recorded decision failure states.

    Read from the details `_provider_error` recorded. None for a decision
    failure that no provider answered.
    """

    details = error.details
    if not isinstance(details, dict):
        return None
    code = details.get("provider_code")
    if not isinstance(code, str):
        return None
    attempts = details.get("retry_attempts")
    raw_upstream = details.get(UPSTREAM_ERROR_KEY)
    upstream = (
        UpstreamErrorText.model_validate(raw_upstream)
        if isinstance(raw_upstream, dict)
        else None
    )
    category = details.get("provider_category")
    cause_type = details.get("cause_type", details.get("error_type"))
    cause = details.get("details")
    status = details.get("status")
    elapsed_ms = details.get("elapsed_ms")
    response_shape = details.get("response_shape")
    calls = len(error.prior_attempts) + (1 if error.provider_called else 0)
    return ModelRequestFailure(
        code=ProviderErrorCode(code),
        attempts=attempts
        if details.get("retry_exhausted") and isinstance(attempts, int)
        else None,
        upstream=upstream,
        category=ProviderErrorCategory(category) if isinstance(category, str) else None,
        cause_type=cause_type if isinstance(cause_type, str) else None,
        cause=cause if isinstance(cause, str) and cause else None,
        status=status
        if isinstance(status, int) and not isinstance(status, bool)
        else None
        if upstream is None
        else upstream.status,
        elapsed_ms=float(elapsed_ms)
        if isinstance(elapsed_ms, int | float) and not isinstance(elapsed_ms, bool)
        else None,
        response_shape=response_shape if isinstance(response_shape, str) else None,
        calls=calls or None,
    )


def inference_request_failed(
    error: ProviderError, *, model_id: str
) -> InferenceRequestFailed:
    """The failure an Inference ends with when its model request failed."""

    recorded = _provider_error(error, model_id=model_id)
    return InferenceRequestFailed(
        f"Context inference failed: {error.code}",
        agent_sentence=recorded.agent_sentence,
        model_failure=recorded_model_request_failure(recorded),
    )


def _provider_error(
    error: ProviderError,
    *,
    model_id: str,
    compression_missing_call: bool = False,
) -> SyscallError:
    diagnostic_keys = (
        "provider",
        "model",
        "event_type",
        "upstream_code",
        "upstream_message",
        "retry_exhausted",
        "retry_attempts",
        "timeout_owner",
        "timeout_reason",
        "timeout_seconds",
        "transport_phase",
        "headers_received",
        "cause_type",
        "error_type",
        "last_provider_category",
        "last_provider_code",
        "last_provider_location",
        "last_provider_provider",
        "last_provider_error_type",
        "last_provider_cause_type",
        "last_provider_transport_phase",
        "last_provider_upstream_code",
        "last_provider_timeout_reason",
        "response_shape",
        "completion_shape",
        "output_item_counts",
        OUTPUT_LIMIT_CODE_KEY,
        ITEM_CEILING_TEXT_KEY,
        "content_characters",
        "content_excerpt",
        "tool_call_count",
        "status",
        "details",
        "elapsed_ms",
        UPSTREAM_ERROR_KEY,
    )
    details = {
        key: value
        for key in diagnostic_keys
        if (value := error.context.get(key)) is not None
    }
    details.update(
        {
            "provider_category": error.category.value,
            "provider_code": error.code.value,
            "provider_location": error.location,
            "model": details.get("model", model_id),
        }
    )
    class_sentence = provider_failure_class_sentence(error)
    shape = error.context.get("completion_shape")
    sentence = (
        step_sentence(StepSentence.ITEM_CEILING)
        if shape == StepCompletionShape.NO_CALL.value
        and isinstance(error.context.get("output_item_counts"), dict)
        else step_sentence(StepSentence.MALFORMED)
        if shape == StepCompletionShape.MALFORMED_CALL.value
        else step_sentence(StepSentence.FILTERED)
        if shape == StepCompletionShape.FILTERED.value
        else step_sentence(
            StepSentence.COMPRESSION_NO_CALL
            if compression_missing_call
            else StepSentence.NO_CALL_EXHAUSTED
            if error.context.get("correction_exhausted")
            else StepSentence.NO_CALL_CORRECTION
        )
        if shape == StepCompletionShape.NO_CALL.value
        else provider_failure_statement(error, class_sentence)
    )
    return SyscallError(
        category=(
            SyscallErrorCategory.TIMEOUT
            if error.code is ProviderErrorCode.TIMEOUT
            else SyscallErrorCategory.EXTERNAL
        ),
        code=SyscallErrorCode(error.code.value),
        developer=DeveloperDiagnostic(summary=class_sentence),
        agent_sentence=sentence,
        details=details,
        usage=error.usage,
        prior_attempts=error.prior_attempts,
        provider_called=error.provider_called,
    )


__all__ = [
    "ITEM_CEILING_TEXT_KEY",
    "OUTPUT_LIMIT_CODE_KEY",
    "InferenceRunEnded",
    "LiveStepInputProvider",
    "RegistryStepLlm",
    "StepLlmPort",
    "is_item_ceiling_stop",
    "is_missing_native_tool_call",
    "is_output_limit_stop",
    "recorded_model_request_failure",
    "step_tool_request_kwargs",
]
