"""The trajectory members of native work: its model requests and its CodeRuns.

A Context holds one index row per model request and per CodeRun.
What the model answered and the code it submitted stay in the Messages those
rows name, and what each request said in the Message recorded before it was
sent. The export reads both from the Context's log.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.message import Message
from perdura.abi.observability import InterruptedCallReason
from perdura.abi.plugin.provider import ModelCompletion, ProviderAttempt
from perdura.app.inference_prompt_record import inference_prompt_message_id
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.python_value_repository import python_value_id
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_definitions import (
    CodeRunSubmitted,
    InferenceEnded,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import (
    FAILED_REQUEST_FINISH_REASON,
    INFERENCE_CONTEXT_FULL,
    CodeRunRecord,
    InferenceContextFull,
    InferenceTurnRecord,
)
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptPurpose,
    InferencePromptRecorded,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    OPERATION,
    RESULT_VERSION,
    TURN,
    WORK_ITEM,
)
from perdura.kernel.context.submitted_code import code_of, whole_answer
from perdura.kernel.execution.python_value import (
    PythonValueProducer,
    PythonValueProducerId,
    PythonValueProducerKind,
    PythonValueSlot,
)
from perdura.primitive.identities import LogPosition, MessageId, OperationId
from pydantic import JsonValue

type Row = dict[str, object]

_MESSAGE_PAGE = 200
# A prompt can fill a model's context, so few are held whole at once.
_PROMPT_PAGE = 10
REJECTED_ANSWER = "rejected_answer"


@dataclass(frozen=True)
class NativeMessages:
    """The Messages that hold the bodies of a Context's native work."""

    # Each model request and CodeRun submission the rows name.
    by_id: Mapping[MessageId, Message] = field(default_factory=dict)
    # Each inference that ended because its context was full, oldest first.
    context_full: tuple[Message, ...] = ()
    # One line per recorded prompt, in the order they were sent.
    prompts: tuple[Row, ...] = ()


def recorded_turns(rows: ContextRows) -> tuple[InferenceTurnRecord, ...]:
    """Every model request of the Context, in the order they completed."""

    return tuple(sorted(rows.all(TURN), key=lambda turn: turn.seq))


def recorded_code_runs(rows: ContextRows) -> tuple[CodeRunRecord, ...]:
    """Every CodeRun of the Context, in submission order."""

    return tuple(sorted(rows.all(CODE_RUN_RECORD), key=lambda record: record.seq))


class NativeWork(NamedTuple):
    """The model requests and CodeRuns whose Messages the export reads."""

    turns: tuple[InferenceTurnRecord, ...]
    code_runs: tuple[CodeRunRecord, ...]

    @classmethod
    def of(cls, rows: ContextRows) -> NativeWork:
        return cls(recorded_turns(rows), recorded_code_runs(rows))


async def read_native_messages(
    log: SQLiteMessageLog, work: NativeWork
) -> NativeMessages:
    named = dict.fromkeys(
        (
            *(turn.message_id for turn in work.turns),
            *(record.submitted_message_id for record in work.code_runs),
        )
    )
    found = await log.get_many(tuple(named))
    full: list[Message] = []
    after = LogPosition(0)
    while True:
        page = await log.read_by_name(
            INFERENCE_CONTEXT_FULL, after=after, limit=_MESSAGE_PAGE
        )
        for position, _version, message in page:
            after = position
            full.append(message)
        if len(page) < _MESSAGE_PAGE:
            break
    return NativeMessages(
        by_id={identity: positioned[2] for identity, positioned in found.items()},
        context_full=tuple(full),
        prompts=tuple(await _prompt_rows(log, work.turns)),
    )


async def _prompt_rows(
    log: SQLiteMessageLog, turns: tuple[InferenceTurnRecord, ...]
) -> list[Row]:
    """One line per recorded prompt; a turn's line extends the turn before it.

    The conversation of one inference only grows, so a line that names an
    earlier one holds only the messages it adds to it. A naming request belongs
    to no inference, so its line names the one it asked a name for; work
    recorded as Steps has none.
    """

    inferences = {
        turn.run_id: turn.inference_id for turn in turns if turn.run_id is not None
    }
    rows: list[Row] = []
    earlier: tuple[MessageId, OperationId, list[JsonValue]] | None = None
    after = LogPosition(0)
    while True:
        page = await log.read_by_name(
            INFERENCE_PROMPT_RECORDED, after=after, limit=_PROMPT_PAGE
        )
        for position, _version, message in page:
            after = position
            fact = message.data
            if not isinstance(fact, InferencePromptRecorded) or not isinstance(
                fact.messages, list
            ):
                raise ValueError(
                    "A prompt record holds no conversation; "
                    f"message_id={message.meta.id!r}"
                )
            sent = fact.messages
            extended = (
                earlier
                if earlier is not None
                and earlier[1] == fact.inference_id
                and sent[: len(earlier[2])] == earlier[2]
                else None
            )
            named = (
                inferences.get(fact.run_id)
                if fact.purpose is InferencePromptPurpose.NAMING
                else None
            )
            rows.append(
                {
                    "message_id": str(message.meta.id),
                    **fact.model_dump(mode="json", exclude={"messages", "run_id"}),
                    "names_inference_id": None if named is None else str(named),
                    "extends_message_id": None
                    if extended is None
                    else str(extended[0]),
                    "messages": sent if extended is None else sent[len(extended[2]) :],
                }
            )
            if fact.inference_id is not None:
                earlier = (message.meta.id, fact.inference_id, sent)
        if len(page) < _PROMPT_PAGE:
            return rows


def operation_code_runs(rows: ContextRows) -> dict[OperationId, CodeRunRecord]:
    """The CodeRun that committed each Operation, for those a CodeRun did."""

    return {
        operation.operation_id: record
        for record in recorded_code_runs(rows)
        for operation in code_run_operations(rows, record)
    }


def code_run_operations(
    rows: ContextRows, record: CodeRunRecord
) -> tuple[OperationRecord, ...]:
    if record.claim_id is None:
        return ()
    return rows.where(OPERATION, "claim", str(record.claim_id))


@dataclass(frozen=True)
class _ModelRequest:
    """One model request: what the provider answered, or how it failed."""

    fact: CodeRunSubmitted | InferenceEnded | InferenceRequestRecorded
    # The answer as the provider gave it, and as this build reads it.
    answer: JsonValue
    completion: ModelCompletion | None
    # The calls that failed before the answer, or every call without one.
    failed_calls: tuple[ProviderAttempt, ...]

    @property
    def recorded(self) -> InferenceRequestRecorded | None:
        """The record of a request that neither ran code nor ended its Inference."""

        return self.fact if isinstance(self.fact, InferenceRequestRecorded) else None

    @property
    def outcome(self) -> str:
        if isinstance(self.fact, CodeRunSubmitted):
            return "code"
        if isinstance(self.fact, InferenceEnded):
            return "ended"
        if self.fact.interrupted is not None:
            return "interrupted"
        return "failed" if self.completion is None else "rejected"

    @property
    def calls(self) -> list[Row]:
        """Every provider call it made; the one that answered has no code."""

        calls: list[Row] = [call.model_dump(mode="json") for call in self.failed_calls]
        if self.completion is not None:
            usage = self.completion.usage.model_dump(mode="json")
            calls.append({"code": None, "usage": usage})
        if self.recorded is not None and self.recorded.interrupted is not None:
            calls.append(
                {
                    "code": InterruptedCallReason.INTERRUPTED.value,
                    **self.recorded.interrupted.model_dump(mode="json"),
                }
            )
        return calls


def _model_request(
    rows: ContextRows, messages: NativeMessages, turn: InferenceTurnRecord
) -> _ModelRequest:
    fact = messages.by_id[turn.message_id].data
    if not isinstance(
        fact, CodeRunSubmitted | InferenceEnded | InferenceRequestRecorded
    ):
        raise ValueError(
            f"An Inference turn names no model request; message_id={turn.message_id!r}"
        )
    answer = (
        whole_answer(rows, fact)
        if isinstance(fact, CodeRunSubmitted)
        else fact.provider_completion
    )
    if answer is None:
        return _ModelRequest(
            fact,
            None,
            None,
            fact.calls if isinstance(fact, InferenceRequestRecorded) else (),
        )
    completion = ModelCompletion.model_validate(answer)
    return _ModelRequest(fact, answer, completion, completion.prior_attempts)


def _prompt_id(rows: ContextRows, turn: InferenceTurnRecord) -> str | None:
    """The prompt of the sending that was answered, not of one before it."""

    if turn.requested_at is None:
        return None
    return str(
        inference_prompt_message_id(
            context_id=rows.context.context_id,
            run_id=turn.run_id,
            inference_id=turn.inference_id,
            turn=turn.turn,
            requested_at=turn.requested_at,
        )
    )


def _maintenance(rows: ContextRows, turn: InferenceTurnRecord) -> bool:
    admission = rows.get(INFERENCE, str(turn.inference_id))
    return admission is not None and admission.maintenance


def _released(messages: NativeMessages, turn: InferenceTurnRecord) -> bool:
    """A turn the upgrade made of a released Step's model call.

    It names the call's own Message, which records no native request.
    """

    message = messages.by_id.get(turn.message_id)
    return turn.run_id is not None and not (
        message is not None
        and isinstance(
            message.data, CodeRunSubmitted | InferenceEnded | InferenceRequestRecorded
        )
    )


def _released_row(rows: ContextRows, turn: InferenceTurnRecord) -> Row:
    """The line of a released model call, from what its turn kept."""

    admission = rows.get(INFERENCE, str(turn.inference_id))
    failed = turn.finish_reason == FAILED_REQUEST_FINISH_REASON
    answered = len(turn.usages) - (0 if failed else 1)
    return {
        "seq": turn.seq,
        "message_id": str(turn.message_id),
        "context_id": str(rows.context.context_id),
        "inference_id": str(turn.inference_id),
        "run_id": None if turn.run_id is None else str(turn.run_id),
        "turn": turn.turn,
        "input_message_id": None
        if admission is None
        else str(admission.origin.input_message_id),
        "prompt_message_id": None,
        "maintenance": _maintenance(rows, turn),
        "model_id": turn.model_id,
        "requested_at": turn.requested_at,
        "completed_at": turn.completed_at,
        "outcome": "failed"
        if failed
        else ("ended" if turn.code_run_id is None else "code"),
        "finish_reason": turn.finish_reason,
        "response": None,
        "assistant_text": None,
        "problem": None,
        "failure": None,
        "calls": [
            {
                "code": None
                if index >= answered
                else (
                    str(turn.failure_codes[index])
                    if index < len(turn.failure_codes)
                    else None
                ),
                "usage": None if usage is None else usage.model_dump(mode="json"),
            }
            for index, usage in enumerate(turn.usages)
        ],
        "code_run_id": None if turn.code_run_id is None else str(turn.code_run_id),
    }


def inference_rows(rows: ContextRows, messages: NativeMessages) -> list[Row]:
    """One line per model request, in the order they completed."""

    lines: list[Row] = []
    prompts = {row["message_id"] for row in messages.prompts}
    for turn in recorded_turns(rows):
        if _released(messages, turn):
            lines.append(_released_row(rows, turn))
            continue
        prompt = _prompt_id(rows, turn)
        request = _model_request(rows, messages, turn)
        recorded, completion = request.recorded, request.completion
        admission = rows.get(INFERENCE, str(turn.inference_id))
        lines.append(
            {
                "seq": turn.seq,
                "message_id": str(turn.message_id),
                "context_id": str(rows.context.context_id),
                "inference_id": str(turn.inference_id),
                "run_id": None if turn.run_id is None else str(turn.run_id),
                "turn": turn.turn,
                "input_message_id": None
                if admission is None
                else str(admission.origin.input_message_id),
                "prompt_message_id": prompt if prompt in prompts else None,
                "maintenance": _maintenance(rows, turn),
                "model_id": turn.model_id,
                "requested_at": turn.requested_at,
                "completed_at": turn.completed_at,
                "outcome": request.outcome,
                "finish_reason": turn.finish_reason,
                "response": request.answer,
                "assistant_text": None if completion is None else completion.content,
                "problem": None if recorded is None else recorded.problem,
                "failure": None
                if recorded is None or recorded.failure is None
                else recorded.failure.value,
                "calls": request.calls,
                "code_run_id": None
                if turn.code_run_id is None
                else str(turn.code_run_id),
            }
        )
    return lines


def request_deviations(rows: ContextRows, messages: NativeMessages) -> dict[str, int]:
    """How often a provider call failed or an answer could not run, by cause."""

    deviations: Counter[str] = Counter()
    for turn in recorded_turns(rows):
        if _released(messages, turn):
            deviations.update(str(code) for code in turn.failure_codes)
            continue
        request = _model_request(rows, messages, turn)
        deviations.update(
            call.cause or call.code.value for call in request.failed_calls
        )
        if request.outcome == "rejected":
            deviations[REJECTED_ANSWER] += 1
    return dict(deviations)


def _archived(archived: ArchivedCodeRun) -> Row:
    """What a released Step kept, naming the whole text of a shortened output.

    The Step stored that text under its own identity.
    """

    whole = python_value_id(
        PythonValueProducer(
            kind=PythonValueProducerKind.STEP,
            producer_id=PythonValueProducerId(archived.code_run_id),
        ),
        PythonValueSlot.STEP_TEXT_OUTPUT,
    )
    return {
        **archived.model_dump(mode="json", exclude={"code"}),
        "stdout_python_value_id": str(whole) if archived.stdout_omitted else None,
    }


def code_run_rows(
    rows: ContextRows,
    messages: NativeMessages,
    workspace_changed: Collection[str],
) -> list[Row]:
    """One line per CodeRun, in submission order, with its settlement."""

    lines: list[Row] = []
    archive = {item.code_run_id: item for item in rows.all(CODE_RUN_ARCHIVE)}
    for record in recorded_code_runs(rows):
        # A CodeRun a released build ran as a Step has no submission: its
        # code and what it did are archived.
        archived = archive.get(str(record.code_run_id))
        if archived is not None:
            code, notify = archived.code, None
        else:
            submission = rows.get(CODE_RUN, str(record.code_run_id))
            if submission is None:
                raise ValueError(f"A CodeRun has no submission; {record.code_run_id=}")
            code, notify = (
                code_of(rows, record.code_run_id),
                submission.effective_notify.value,
            )
        turn = (
            None
            if record.turn_message_id is None
            else rows.get(TURN, str(record.turn_message_id))
        )
        settlement = rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))
        lines.append(
            {
                "seq": record.seq,
                "code_run_id": str(record.code_run_id),
                "context_id": str(rows.context.context_id),
                "origin": record.origin.value,
                "title": record.title,
                "inference_id": None if turn is None else str(turn.inference_id),
                "turn": None if turn is None else turn.turn,
                "subscription_id": None
                if record.subscription_id is None
                else str(record.subscription_id),
                "submitted_at": record.submitted_at,
                "started_at": record.started_at,
                "settled_at": record.settled_at,
                "code": code,
                "notify": notify,
                "outcome": None if settlement is None else settlement.outcome.value,
                "settlement": None
                if settlement is None
                else settlement.model_dump(mode="json"),
                "operation_ids": [
                    str(operation.operation_id)
                    for operation in code_run_operations(rows, record)
                ],
                "work_item_ids": [str(item) for item in record.work_item_ids],
                "workspace_changed": str(record.code_run_id) in workspace_changed,
                "archived": None if archived is None else _archived(archived),
            }
        )
    return lines


def context_full_rows(messages: NativeMessages) -> list[Row]:
    """One line per inference that ended because its context was full."""

    rows: list[Row] = []
    for message in messages.context_full:
        fact = InferenceContextFull.model_validate(message.data, from_attributes=True)
        rows.append(
            {
                "message_id": str(message.meta.id),
                "at": message.meta.at,
                "context_id": str(fact.context_id),
                "inference_id": str(fact.inference_origin.operation_id),
                "run_id": None
                if fact.inference_origin.run_id is None
                else str(fact.inference_origin.run_id),
                "input_message_id": str(fact.input_message_id),
                "reason": fact.reason,
            }
        )
    return rows


def work_item_rows(rows: ContextRows) -> list[Row]:
    """One line per WorkItem, with every result version published for it."""

    return [
        {
            **item.model_dump(mode="json"),
            "result_versions": [
                stored.version.model_copy(
                    update={"title": stored.attribution.title}
                ).model_dump(mode="json")
                for stored in rows.where(
                    RESULT_VERSION, "work_item", str(item.work_item_id)
                )
            ],
        }
        for item in rows.all(WORK_ITEM)
    ]


__all__ = [
    "NativeMessages",
    "NativeWork",
    "code_run_operations",
    "code_run_rows",
    "context_full_rows",
    "inference_rows",
    "operation_code_runs",
    "read_native_messages",
    "recorded_code_runs",
    "recorded_turns",
    "request_deviations",
    "work_item_rows",
]
