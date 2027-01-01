"""The model loop of a native inference and the code tool it offers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial

from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_limit import RunLimit
from perdura.abi.plugin.media_delivery import (
    MEDIA_HISTORY_KEY,
    MediaDeliveryReport,
    MediaHistory,
)
from perdura.abi.plugin.ownership import ContributionOwnerChain
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
)
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    ends_with_provider_stop,
)
from perdura.app.code_run_submission import (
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
from perdura.app.code_tool_contract import (
    CODE_TOOL_NAME,
    code_tool_request_kwargs,
    code_tools,
)
from perdura.app.code_tool_loop import (
    CodeObservations,
    CodeRunReads,
    answer_messages,
    await_code_result,
    code_run_name_collisions,
    messages_waiting,
    one_before_the_limit,
    render_code_tool_result,
    render_rejected_answer,
    settled_code_observations,
    settled_outside_window,
)
from perdura.app.code_windows import CodeWindows
from perdura.app.inference_prompt_record import record_inference_prompt
from perdura.app.open_model_requests import OpenModelRequests
from perdura.app.secret_reads import with_secrets
from perdura.infra.runtime.execution.model_request import (
    snapshot_request_kwargs,
    to_llm_message,
)
from perdura.infra.runtime.execution.output_limit_code import (
    output_limit_excerpt,
    salvage_output_limit_code,
)
from perdura.kernel.agent.llm_registry import LLMRegistryPort
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceAdmission,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_sections import (
    ContextEntry,
    PromptChange,
    PromptRoom,
    PromptSending,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE
from perdura.kernel.context.section_rows import sections_head
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_provider_message import (
    request_chars,
)
from perdura.kernel.execution.inference_prompt import InferenceFacts
from perdura.kernel.execution.media_history import (
    fold_media_reports,
    request_media_showings,
)
from perdura.kernel.execution.models import ModelRequestFailure
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.run.failure import InferenceRequestFailed
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
)
from returns.result import Failure, Result, Success

CODE_TOOL_MAX_TURNS = 64
_MALFORMED_CALL_CORRECTIONS = 2
_REFUSED_FOR_SIZE = "the model provider refused the request for its size"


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
    code call commits a CodeRun and waits for it inside the call's window; the
    result, or the note that it runs on in the background, is the tool result
    of the next turn. An answer that cannot run is told why the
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
    # Masked in the record each request leaves.
    secret_values: Callable[[], Mapping[str, str]]
    temperature: float = 0.0
    retry: RetryConfig = field(default_factory=RetryConfig)
    # Reads the CodeRun queue for the tool window; absent, a code call ends
    # the inference.
    state_access: CodeRunReads | None = None
    # Shared with the code lane that settles this Context's code, which
    # asks whether the inference still waits for it.
    code_windows: CodeWindows = field(default_factory=CodeWindows)
    # Read by the command that ends this inference while a request is open.
    open_requests: OpenModelRequests = field(default_factory=OpenModelRequests)
    # Raises when a stored rule forbids the model; asked before each request.
    require_model: Callable[[str], None] | None = None
    max_turns: int = CODE_TOOL_MAX_TURNS
    skill_update: (
        Callable[
            [tuple[ExecutionSkillPin, ...], tuple[ExecutionSkillPin, ...]],
            tuple[PromptChange, ...],
        ]
        | None
    ) = None

    async def complete(
        self,
        *,
        model_id: str,
        snapshot: AgentPromptSnapshot,
        facts: InferenceFacts | None = None,
        inputs: tuple[tuple[MessageId, ContextEntry], ...] = (),
        inference_id: OperationId,
        goal_revision: int,
        deadline: Callable[[], LocalDeadline],
        admission_deadline: Callable[[], LocalDeadline],
        conversation_anchor: MessageId | None = None,
        inference_origin: ContextInferenceOrigin | None = None,
        maintenance: bool = False,
        room: PromptRoom | None = None,
        room_for: Callable[[ContextRows], PromptRoom] | None = None,
        sending: PromptSending | None = None,
        steps_left: int | None = None,
        progress_limit: int = 5,
        continues: bool = False,
        skill_pins: tuple[ExecutionSkillPin, ...] = (),
        progress_limited: bool = False,
        progress_reminder: float | None = None,
    ) -> Result[CodeInferenceCompletion, ProviderError]:
        looping = self.state_access is not None
        messages = [to_llm_message(message) for message in snapshot.provider_messages]
        # Maintenance is what a full context waits for, so it never waits itself.
        full_origin = None if maintenance or not looping else inference_origin
        sent_chars = request_chars(snapshot.provider_messages)
        code_options = code_tool_request_kwargs()
        # What each earlier request of this inference carried and what its
        # committed completion reported about that media, oldest first.
        sent_media: list[tuple[dict[str, int], MediaDeliveryReport | None]] = []
        if self.state_access is not None:
            reports = await self.state_access.read(
                self.context_id, lambda rows: sections_head(rows).refusals
            )
            if reports:
                shown_now = request_media_showings(messages)
                sent_media.extend((shown_now, report) for report in reports)
        service = None
        tools_open = not progress_limited
        corrections = 0
        turn = 0
        inline: tuple[PromptChange, ...] = ()
        while True:
            turn_key = turn if looping else None
            offered = tools_open and turn < self.max_turns
            if turn and room_for is not None and self.state_access is not None:
                room = await self.state_access.read(self.context_id, room_for)
            budget_chars = None if room is None else room.budget
            over_budget = budget_chars is not None and sent_chars > budget_chars
            if not turn and sending is not None and budget_chars is not None:
                over_budget = (
                    sending.whole_chars is not None
                    and max(sent_chars, sending.whole_chars) > budget_chars
                )
            full = over_budget or (steps_left is not None and turn >= steps_left)
            answered = len(messages) > len(snapshot.provider_messages)
            recorded = await read_model_inference(
                self.reader,
                context_id=self.context_id,
                inference_id=inference_id,
                turn=turn_key,
            )
            if recorded is None:
                if turn and inference_origin is not None and self.state_access:
                    admission = await self.state_access.read(
                        self.context_id,
                        partial(_admission, operation_id=inference_origin.operation_id),
                    )
                    if (
                        admission is None
                        or admission.lifecycle is None
                        or admission.lifecycle.phase is not InferencePhase.QUEUED
                    ):
                        # A cancelled or paused Inference cannot read another code result inline.
                        raise InferenceRunEnded(inference_origin.operation_id)
                if full_origin is not None and (
                    over_budget or (steps_left is not None and turn > steps_left)
                ):
                    return await self._end_full(
                        full_origin,
                        conversation_anchor,
                        "the observation window or context budget was exceeded",
                        admission_deadline(),
                        progress_limited=not tools_open,
                    )
                if room is not None and sent_chars > room.input_limit:
                    summary = "The request exceeds the model input limit"
                    raise InferenceRequestFailed(
                        summary,
                        agent_sentence=stated_text_sentence(
                            None,
                            summary,
                            FailureClause.DID_NOT_COMPLETE,
                            subject="This Agent",
                        ),
                        model_failure=None,
                        limit=RunLimit.CONTEXT_WINDOW,
                    )
                if self.require_model is not None:
                    self.require_model(model_id)
                if service is None:
                    service = await _until_host_stop(
                        partial(self.registry.get, model_id, chain=self.chain)
                    )
                options = snapshot_request_kwargs(
                    snapshot,
                    context_id=self.context_id,
                    model_id=model_id,
                    tool_options={**code_options} if offered else {},
                )
                requested_at = self.clock()
                if inference_origin is not None:
                    await record_inference_prompt(
                        self.writer,
                        context_id=self.context_id,
                        run_id=inference_origin.run_id,
                        inference_id=inference_id,
                        turn=turn,
                        maintenance=maintenance,
                        model_id=model_id,
                        messages=messages,
                        sent_chars=sent_chars,
                        room=room,
                        sending=sending,
                        snapshot=snapshot,
                        facts=facts,
                        inputs=inputs,
                        prefix=options.get("prompt_cache_directive"),
                        inline=inline,
                        full=full,
                        tools=code_tools() if offered else (),
                        secret_values=await _until_host_stop(self.secret_values),
                        requested_at=requested_at,
                        deadline=admission_deadline(),
                    )
                try:
                    result = await service.complete(
                        messages,
                        temperature=self.temperature,
                        deadline=deadline(),
                        stream_idle_timeout_seconds=self.retry.stream_idle_timeout_seconds,
                        model_name=model_id,
                        request_kwargs=_with_media_history(
                            options,
                            fold_media_reports(sent_media, model=model_id),
                        ),
                        context_id=self.context_id,
                        inference_id=None
                        if inference_origin is None
                        else inference_origin.operation_id,
                        calls=None
                        if inference_origin is None
                        else self.open_requests.open(
                            self.context_id, inference_origin, turn, requested_at
                        ),
                    )
                except ProviderRequestStopped:
                    if looping and inference_origin is not None:
                        await self._record_stopped(
                            inference_origin=inference_origin,
                            turn=turn,
                            progress_limit=progress_limit,
                            requested_at=requested_at,
                            admission_deadline=admission_deadline(),
                        )
                    raise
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
                            progress_reminder=progress_reminder,
                        )
                        recorded = RecordedInference(completion, receipt)
                        self.open_requests.recorded(self.context_id)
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
                        self.open_requests.recorded(self.context_id)
                    if refused is not None:
                        raise refused
                    if isinstance(outcome, ProviderError):
                        if (
                            full_origin is not None
                            and outcome.calls()
                            and _ran_full(
                                outcome.code, continues=continues, answered=answered
                            )
                        ):
                            return await self._end_full(
                                full_origin,
                                conversation_anchor,
                                _REFUSED_FOR_SIZE,
                                admission_deadline(),
                                progress_limited=not tools_open,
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
            if recorded.completion is not None:
                sent_media.append(
                    (
                        request_media_showings(messages),
                        recorded.completion.media_delivery,
                    )
                )
            if recorded.request is not None:
                request = recorded.request
                if request.failure is not None:
                    if full_origin is not None and _ran_full(
                        request.failure, continues=continues, answered=answered
                    ):
                        return await self._end_full(
                            full_origin,
                            conversation_anchor,
                            _REFUSED_FOR_SIZE,
                            admission_deadline(),
                            progress_limited=not tools_open,
                        )
                elif recorded.completion is not None:
                    if not offered:
                        raise _answer_after_close(limited=not tools_open)
                    if recorded.completion.malformed_call is not None:
                        if corrections == _MALFORMED_CALL_CORRECTIONS:
                            raise _malformed_call_failure(request.problem)
                        corrections += 1
                    tools_open = not request.progress_limited
                    told = answer_messages(
                        _rejected_answer(recorded.completion),
                        render_rejected_answer(
                            request.problem or "",
                            closed=not tools_open,
                            last_one=one_before_the_limit(
                                request.progress, progress_limit
                            ),
                        ),
                    )
                    messages.extend(to_llm_message(message) for message in told)
                    sent_chars += request_chars(told)
                turn += 1
                continue
            completion, receipt = recorded.completion, recorded.receipt
            corrections = 0
            if (
                receipt is None
                or completion is None
                or not looping
                or self.state_access is None
            ):
                return Success(
                    CodeInferenceCompletion(completion=completion, receipt=receipt)
                )
            if inference_origin is None or turn_key is None:
                raise ValueError("A code window requires its inference and turn")
            settlement = await await_code_result(
                self.state_access,
                self.code_windows,
                context_id=self.context_id,
                inference_id=inference_origin.operation_id,
                turn=turn_key,
                receipt=receipt,
            )
            collisions = await code_run_name_collisions(
                self.state_access, self.context_id, receipt
            )
            observations = (
                CodeObservations()
                if settlement is None
                else await settled_code_observations(
                    self.state_access, self.context_id, settlement
                )
            )
            waiting = (
                await messages_waiting(self.state_access, self.context_id, receipt)
                if settlement is None
                else ()
            )
            ended = (
                await settled_outside_window(
                    self.state_access, self.context_id, receipt
                )
                if settlement is None
                else None
            )
            inline = ()
            if settlement is not None and settlement.inference_skill_pins is not None:
                pins = settlement.inference_skill_pins
                if pins != skill_pins and self.skill_update is not None:
                    inline = self.skill_update(skill_pins, pins)
                skill_pins = pins
            told = answer_messages(
                completion,
                render_code_tool_result(
                    receipt,
                    settlement,
                    collisions,
                    calls_not_run(completion),
                    observations,
                    "\n\n".join(change.render() for change in inline),
                    waiting,
                    ended,
                    settlement is not None
                    and one_before_the_limit(settlement.progress, progress_limit),
                ),
            )
            messages.extend(to_llm_message(message) for message in told)
            sent_chars += request_chars(told)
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
        progress_reminder: float | None,
    ) -> CodeSubmissionReceipt | None:
        """Commit the answer's code, or the end of an inference that calls none."""

        calls = bool(completion.tool_calls) or completion.malformed_call is not None
        require_finished_answer(completion)
        if not offered and calls:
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
                progress_reminder=progress_reminder,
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

    async def _record_stopped(
        self,
        *,
        inference_origin: ContextInferenceOrigin,
        turn: int,
        progress_limit: int,
        requested_at: OccurredAt,
        admission_deadline: LocalDeadline,
    ) -> None:
        """Keep the calls a request the Host stop ended had made.

        The stop decides how the request ended, so a record that does not go
        through never turns it into a failure of the inference.
        """

        stopped = self.open_requests(self.context_id)
        if stopped is None:
            return
        try:
            await record_inference_request(
                self.writer,
                context_id=self.context_id,
                inference_origin=inference_origin,
                turn=turn,
                outcome=stopped,
                progress_limit=progress_limit,
                requested_at=requested_at,
                occurred_at=self.clock(),
                admission_deadline=admission_deadline,
            )
        except Exception as error:
            logger.opt(exception=error).warning(
                "[context-inference] a stopped model request was not recorded; "
                "context_id={} inference_id={} turn={}",
                self.context_id,
                inference_origin.operation_id,
                turn,
            )

    async def _end_full(
        self,
        origin: ContextInferenceOrigin,
        conversation_anchor: MessageId | None,
        reason: str,
        admission_deadline: LocalDeadline,
        *,
        progress_limited: bool,
    ) -> Result[CodeInferenceCompletion, ProviderError]:
        await end_full_inference(
            self.writer,
            context_id=self.context_id,
            inference_origin=origin,
            conversation_anchor=conversation_anchor,
            reason=reason,
            progress_limited=progress_limited,
            occurred_at=self.clock(),
            admission_deadline=admission_deadline,
        )
        return Success(CodeInferenceCompletion(completion=None, receipt=None))


async def _until_host_stop[T](attempt: Callable[[], T]) -> T:
    """Read what a request needs. A stop ends the wait, as it ends a request."""

    with ends_with_provider_stop():
        return await with_secrets(attempt)
    raise ProviderRequestStopped(
        "the host stop ended the inference request before its secrets were read"
    )


def _with_media_history(
    request_kwargs: dict[str, object], settled: MediaHistory | None
) -> dict[str, object]:
    """Name what this inference's earlier requests settled about their media.

    A snapshot of a native inference retains no turns, so its own fold is
    the one the adapter reads.
    """

    if settled is not None:
        request_kwargs[MEDIA_HISTORY_KEY] = settled
    return request_kwargs


def _rejected_answer(completion: ModelCompletion) -> ModelCompletion:
    """Replay bounded evidence of a cut answer, with no incomplete tool call."""

    if completion.finish_reason != "length":
        return completion
    excerpt = salvage_output_limit_code(completion, tool_name=CODE_TOOL_NAME)
    return completion.model_copy(
        update={
            "content": excerpt or output_limit_excerpt(completion.content),
            "tool_calls": (),
            "malformed_call": None,
            "additional_calls": (),
        }
    )


def _ran_full(code: ProviderErrorCode, *, continues: bool, answered: bool) -> bool:
    """Whether a failed request ends its inference as full.

    A continued inference refused before any answer has had its Maintenance:
    the refusal is then its failure.
    """

    return code is ProviderErrorCode.CONTEXT_OVERFLOW and (answered or not continues)


def _malformed_call_failure(problem: str | None) -> InferenceRequestFailed:
    summary = f"The model returned a malformed call after {_MALFORMED_CALL_CORRECTIONS} corrections"
    return InferenceRequestFailed(
        summary,
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
        ),
        model_failure=ModelRequestFailure(
            category=ProviderErrorCategory.RESPONSE,
            code=ProviderErrorCode.INVALID_RESPONSE,
            response_shape="malformed_call",
            cause=problem,
        ),
    )


def _answer_after_close(*, limited: bool) -> InferenceRequestFailed:
    """The failure of an inference that still cannot end once the tool closed."""

    summary = (
        "No progress in consecutive CodeRuns and answers, and the model returned "
        "an invalid or unfinished answer after the code tool was closed"
        if limited
        else "The model returned an invalid or unfinished answer after its last turn"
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
    """The admitted Inference ended before its next turn."""

    def __init__(self, inference_id: OperationId) -> None:
        super().__init__(f"The Inference ended before its next turn: {inference_id}")
        self.inference_id = inference_id


__all__ = [
    "CODE_TOOL_MAX_TURNS",
    "CodeInferenceCompletion",
    "InferenceRunEnded",
    "RegistryCodeInference",
]


def _admission(
    rows: ContextRows, *, operation_id: OperationId
) -> InferenceAdmission | None:
    return rows.get(INFERENCE, str(operation_id))
