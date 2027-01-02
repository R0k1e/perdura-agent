"""Authorized reads of CodeRuns, Inference turns and the namespace they leave."""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import NamedTuple, Protocol

from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.provider import ModelCompletion
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result,
)
from perdura.app.archived_code_runs import (
    archived_code_run,
    archived_detail,
)
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import (
    listed_code_run_fact,
    require_code_run,
    require_inference,
)
from perdura.app.code_run_views import (
    code_run_error,
    code_run_view,
    namespace_changes,
    namespace_view,
    usage_view,
)
from perdura.app.inference_prompt_record import inference_prompt_message_id
from perdura.app.inference_prompt_views import (
    recorded_prompt,
    request_messages,
    request_ref,
    request_view,
)
from perdura.app.inference_views import Redact
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunDetailView,
    DashboardCodeRunId,
    DashboardCodeRunPage,
    DashboardCodeRunPromptView,
    DashboardCodeRunRef,
    DashboardCodeRunStopPointView,
    DashboardCodeRunView,
    DashboardNamespaceChanges,
    DashboardNamespaceView,
    DashboardOperationRecordView,
    DashboardPromptRole,
    DashboardProviderMessageView,
    DashboardTextOutputView,
)
from perdura.contracts.dashboard.inferences import (
    DashboardInferenceRequestPage,
    DashboardInferenceRequestRef,
    DashboardInferenceRequestView,
    DashboardInferenceTurnPage,
    DashboardInferenceTurnView,
)
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    encode_message_log_cursor,
)
from perdura.kernel.context.archived_code_run import ArchivedCodeRun, ArchivedTurn
from perdura.kernel.context.code_run_definitions import (
    CodeRunSubmitted,
    InferenceEnded,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_primitives import OUTPUT_TAIL_CHARS
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    InferenceAdmission,
    InferenceTurnRecord,
    inference_public_id,
    inference_turn_public_id,
)
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptRecorded,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, TURN, latest
from perdura.kernel.context.submitted_code import code_of
from perdura.kernel.execution.usage import turn_calls, turn_duration_ms
from perdura.kernel.messaging.message_log import MessageTimeKey, PositionedMessage
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
)
from returns.result import Result

# A retained historical naming request may have been recorded just after its
# Inference settled.
_NAMING_GRACE_SECONDS = 30.0
_REQUEST_SCAN = 50


class CodeRunReadPort(Protocol):
    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT: ...

    async def messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_ids: tuple[MessageId, ...],
    ) -> Mapping[MessageId, PositionedMessage]: ...

    async def named_messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        name: MessageName,
        *,
        high_water: LogPosition,
        before: MessageTimeKey | None,
        not_before: OccurredAt | None,
        limit: int,
    ) -> tuple[PositionedMessage, ...]: ...


def _archived_messages(
    turn: ArchivedTurn,
) -> tuple[DashboardProviderMessageView, ...]:
    return tuple(
        DashboardProviderMessageView(
            role=DashboardPromptRole.USER,
            content=text,
            tool_calls=(),
            tool_call_id=None,
        )
        for text in (turn.mailbox_content, turn.observations_content)
        if text
    )


def _require_limit(limit: int) -> None:
    if not 1 <= limit <= 500:
        raise ValueError("A page limit must be between 1 and 500")


def _has_failure(run: DashboardCodeRunView) -> bool:
    return run.error is not None or any(
        record.error_summary is not None
        for operation in run.operations
        for record in (operation, *operation.effects)
    )


def _mask_operation[Record: DashboardOperationRecordView](
    record: Record, redact: Redact
) -> Record:
    if record.error_summary is None:
        return record
    return record.model_copy(update={"error_summary": redact(record.error_summary)})


def _mask_run(run: DashboardCodeRunView, redact: Redact) -> DashboardCodeRunView:
    if not _has_failure(run):
        return run
    operations = tuple(
        _mask_operation(operation, redact).model_copy(
            update={
                "effects": tuple(
                    _mask_operation(effect, redact) for effect in operation.effects
                )
            }
        )
        for operation in run.operations
    )
    return run.model_copy(
        update={
            "error": None if run.error is None else redact(run.error),
            "operations": operations,
        }
    )


class CodeRunQueries:
    def __init__(
        self,
        port: CodeRunReadPort,
        *,
        clock: Callable[[], OccurredAt],
        failure_mask: Callable[[], Awaitable[Redact]] | None = None,
    ) -> None:
        self._port = port
        self._clock = clock
        self._failure_mask = failure_mask

    async def list_code_runs(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        inference_id: InferenceAddress | None = None,
        after: int | None = None,
        limit: int = 100,
    ) -> Result[DashboardCodeRunPage, BoundaryError]:
        async def read() -> DashboardCodeRunPage:
            _require_limit(limit)
            page = await self._port.read(
                call,
                context_id,
                partial(
                    _code_run_page, inference_id=inference_id, after=after, limit=limit
                ),
            )
            if self._failure_mask is None or not any(map(_has_failure, page.items)):
                return page
            # Read the mask once, after the rows whose failures it must cover.
            redact = await self._failure_mask()
            return page.model_copy(
                update={"items": tuple(_mask_run(run, redact) for run in page.items)}
            )

        return await boundary_result(read)

    async def detail(
        self, call: BoundaryCallContext, context_id: ContextId, code_run_id: str
    ) -> Result[DashboardCodeRunDetailView, BoundaryError]:
        async def read() -> DashboardCodeRunDetailView:
            def shown(
                rows: ContextRows,
            ) -> tuple[
                CodeRunFact,
                DashboardCodeRunView,
                ArchivedCodeRun | None,
                MessageLogCursor,
                DashboardNamespaceChanges | None,
            ]:
                fact = require_code_run(rows, code_run_id)
                return (
                    fact,
                    code_run_view(rows, fact),
                    archived_code_run(rows, code_run_id),
                    encode_message_log_cursor(rows.position),
                    namespace_changes(rows, fact),
                )

            fact, view, archived, cursor, changes = await self._port.read(
                call, context_id, shown
            )
            if archived is not None:
                return archived_detail(
                    archived,
                    view,
                    changes=changes,
                    cursor=cursor,
                    observed_at=self._clock(),
                )
            return _detail(
                fact,
                view,
                changes=changes,
                code=await self._port.read(
                    call,
                    context_id,
                    partial(code_of, code_run_id=CodeRunId(fact.code_run_id)),
                ),
                cursor=cursor,
                observed_at=self._clock(),
            )

        async def masked() -> DashboardCodeRunDetailView:
            detail = await read()
            error = detail.error
            if self._failure_mask is None or (
                error is None and not _has_failure(detail.code_run)
            ):
                return detail
            redact = await self._failure_mask()
            if error is not None:
                error = error.model_copy(
                    update={
                        "summary": redact(error.summary),
                        "traceback": None
                        if error.traceback is None
                        else redact(error.traceback),
                    }
                )
            return detail.model_copy(
                update={"code_run": _mask_run(detail.code_run, redact), "error": error}
            )

        return await boundary_result(masked)

    async def prompt(
        self, call: BoundaryCallContext, context_id: ContextId, code_run_id: str
    ) -> Result[DashboardCodeRunPromptView, BoundaryError]:
        async def read() -> DashboardCodeRunPromptView:
            def recorded(
                rows: ContextRows,
            ) -> tuple[
                InferenceTurnRecord | None,
                ArchivedTurn | None,
            ]:
                fact = require_code_run(rows, code_run_id)
                archived = archived_code_run(rows, code_run_id)
                if archived is not None:
                    return None, rows.facts.archived_turn(archived)
                return fact.turn, None

            turn, saved = await self._port.read(call, context_id, recorded)
            return DashboardCodeRunPromptView(
                context_id=context_id,
                code_run_id=DashboardCodeRunId(code_run_id),
                inputs=saved.visible_messages if saved is not None else (),
                messages=_archived_messages(saved)
                if saved is not None
                else await self._turn_prompt(call, context_id, turn),
            )

        return await boundary_result(read)

    async def _turn_prompt(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        turn: InferenceTurnRecord | None,
    ) -> tuple[DashboardProviderMessageView, ...] | None:
        if turn is None or turn.requested_at is None:
            return None
        identity = inference_prompt_message_id(
            context_id=context_id,
            run_id=turn.run_id,
            inference_id=turn.inference_id,
            turn=turn.turn,
            requested_at=turn.requested_at,
        )
        found = (await self._port.messages(call, context_id, (identity,))).get(identity)
        return None if found is None else request_messages(recorded_prompt(found))

    async def requests(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        *,
        before: MessageId | None = None,
        limit: int = 50,
    ) -> Result[DashboardInferenceRequestPage, BoundaryError]:
        async def read() -> DashboardInferenceRequestPage:
            _require_limit(limit)
            position, admission = await self._port.read(
                call,
                context_id,
                lambda rows: (rows.position, require_inference(rows, inference_id)),
            )
            lifecycle = admission.lifecycle
            settled_at = None if lifecycle is None else lifecycle.settled_at
            key = None
            if before is not None:
                key = _key(await self._request(call, context_id, before, admission))
            elif settled_at is not None:
                # Later requests belong to later Inferences.
                key = MessageTimeKey(
                    occurred_at=OccurredAt(float(settled_at) + _NAMING_GRACE_SECONDS),
                    sequence=LogPosition(max(1, int(position))),
                )
            refs: list[DashboardInferenceRequestRef] = []
            while len(refs) <= limit:
                page = await self._port.named_messages(
                    call,
                    context_id,
                    INFERENCE_PROMPT_RECORDED,
                    high_water=position,
                    before=key,
                    not_before=admission.admitted_at,
                    limit=_REQUEST_SCAN,
                )
                refs.extend(
                    request_ref(item)
                    for item in page
                    if _request_owned_by(recorded_prompt(item), admission)
                )
                if len(page) < _REQUEST_SCAN:
                    break
                key = _key(page[-1])
            return DashboardInferenceRequestPage(
                context_id=context_id,
                inference_id=inference_public_id(admission.origin),
                items=tuple(refs[:limit]),
                next_before=refs[limit - 1].request_id if len(refs) > limit else None,
            )

        return await boundary_result(read)

    async def request(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        request_id: MessageId,
    ) -> Result[DashboardInferenceRequestView, BoundaryError]:
        async def read() -> DashboardInferenceRequestView:
            positioned = (
                await self._port.messages(call, context_id, (request_id,))
            ).get(request_id)

            def view(rows: ContextRows) -> DashboardInferenceRequestView:
                admission = require_inference(rows, inference_id)
                if positioned is None or not _request_owned_by(
                    recorded_prompt(positioned), admission
                ):
                    raise LookupError("This Inference recorded no such request")
                return request_view(
                    positioned,
                    inference_id=inference_public_id(admission.origin),
                )

            return await self._port.read(call, context_id, view)

        return await boundary_result(read)

    async def _request(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        request_id: MessageId,
        admission: InferenceAdmission,
    ) -> PositionedMessage:
        found = (await self._port.messages(call, context_id, (request_id,))).get(
            request_id
        )
        if (
            found is None
            or not isinstance(found[2].data, InferencePromptRecorded)
            or not _request_owned_by(found[2].data, admission)
        ):
            raise LookupError("This Inference recorded no such request")
        return found

    async def namespace(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        code_run_id: str | None = None,
    ) -> Result[DashboardNamespaceView, BoundaryError]:
        async def read() -> DashboardNamespaceView:
            return await self._port.read(
                call,
                context_id,
                partial(
                    namespace_view, observed_at=self._clock(), code_run_id=code_run_id
                ),
            )

        return await boundary_result(read)

    async def turns(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        *,
        after: int | None = None,
        limit: int = 50,
    ) -> Result[DashboardInferenceTurnPage, BoundaryError]:
        async def read() -> DashboardInferenceTurnPage:
            _require_limit(limit)
            shown = await self._port.read(
                call,
                context_id,
                partial(
                    _turn_page, inference_id=inference_id, after=after, limit=limit
                ),
            )
            return shown.page.model_copy(
                update={
                    "observed_at": self._clock(),
                    "items": await self._with_text(call, context_id, shown),
                }
            )

        return await boundary_result(read)

    async def _with_text(
        self, call: BoundaryCallContext, context_id: ContextId, shown: _TurnsShown
    ) -> tuple[DashboardInferenceTurnView, ...]:
        messages = await self._port.messages(
            call,
            context_id,
            tuple(
                message_id
                for message_id in shown.message_ids
                if message_id not in shown.archived
            ),
        )
        return tuple(
            view.model_copy(
                update={
                    "text": shown.archived[message_id]
                    if message_id in shown.archived
                    else _turn_text(messages[message_id])
                }
            )
            for message_id, view in zip(
                shown.message_ids, shown.page.items, strict=True
            )
        )


class _TurnsShown(NamedTuple):
    """One page of turns, before the texts the log holds are added."""

    page: DashboardInferenceTurnPage
    message_ids: tuple[MessageId, ...]
    # The model answer of a CodeRun a released build ran is archived.
    archived: dict[MessageId, str | None]


def _turn_page(
    rows: ContextRows, *, inference_id: InferenceAddress, after: int | None, limit: int
) -> _TurnsShown:
    origin = require_inference(rows, inference_id).origin
    lookup = ("inference", str(origin.operation_id))

    def follows(entry: tuple[int, tuple[str, ...]]) -> bool:
        turn = rows.get(TURN, *entry[1])
        return after is None or (turn is not None and turn.turn > after)

    recorded = rows.keys(TURN, *lookup)
    start = bisect_left(recorded, True, key=follows)
    begun = None if start == 0 else recorded[start - 1][0]
    turns = tuple(
        turn
        for _number, turn in rows.page(
            TURN, RowPage(lookup=lookup, after=begun, limit=limit)
        )
    )
    archived: dict[MessageId, str | None] = {}
    for turn in turns:
        kept = (
            None
            if turn.code_run_id is None
            else archived_code_run(rows, str(turn.code_run_id))
        )
        if kept is not None:
            archived[turn.message_id] = (kept.reply or "").strip() or None
    return _TurnsShown(
        DashboardInferenceTurnPage(
            context_id=rows.context.context_id,
            inference_id=inference_public_id(origin),
            cursor=encode_message_log_cursor(rows.position),
            observed_at=OccurredAt(0),
            items=tuple(_turn_view(rows, turn) for turn in turns),
            next_after=turns[-1].turn if len(recorded) > start + limit else None,
        ),
        tuple(turn.message_id for turn in turns),
        archived,
    )


def _code_run_page(
    rows: ContextRows,
    *,
    inference_id: InferenceAddress | None,
    after: int | None,
    limit: int,
) -> DashboardCodeRunPage:
    if inference_id is None:
        lookup = None
        newest = latest(rows, CODE_RUN_RECORD)
        # Numbers begin at 0 and no CodeRun is ever removed.
        total = 0 if newest is None else newest.seq + 1
    else:
        origin = require_inference(rows, inference_id).origin
        inference_id = inference_public_id(origin)
        lookup = ("inference", str(origin.operation_id))
        total = rows.count(CODE_RUN_RECORD, *lookup)
    start = None
    if after is not None:
        begun = rows.keys(CODE_RUN_RECORD, "number", str(after))
        start = begun[0][0] if begun else None
    page = (
        ()
        if after is not None and after >= 0 and start is None
        else rows.page(
            CODE_RUN_RECORD, RowPage(lookup=lookup, after=start, limit=limit + 1)
        )
    )
    shown = tuple(
        listed_code_run_fact(rows, record) for _number, record in page[:limit]
    )
    return DashboardCodeRunPage(
        context_id=rows.context.context_id,
        inference_id=inference_id,
        items=tuple(code_run_view(rows, fact) for fact in shown),
        total=total,
        next_after=shown[-1].number if len(page) > limit else None,
    )


def _key(positioned: PositionedMessage) -> MessageTimeKey:
    position, _, message = positioned
    return MessageTimeKey(occurred_at=message.meta.at, sequence=position)


def _tail(text: str) -> DashboardTextOutputView | None:
    if not text:
        return None
    # A settlement keeps the end of a stream and does not count what it cut.
    return DashboardTextOutputView(
        text=text, omitted_characters=None if len(text) >= OUTPUT_TAIL_CHARS else 0
    )


def _detail(
    fact: CodeRunFact,
    view: DashboardCodeRunView,
    *,
    code: str,
    changes: DashboardNamespaceChanges | None,
    cursor: MessageLogCursor,
    observed_at: OccurredAt,
) -> DashboardCodeRunDetailView:
    settlement = fact.settlement
    stopped = None if settlement is None else settlement.stopped_at
    decision = None if settlement is None else settlement.decision
    return DashboardCodeRunDetailView(
        code_run=view,
        cursor=cursor,
        observed_at=observed_at,
        code=code,
        namespace_changes=changes,
        value=None if settlement is None else settlement.value_excerpt,
        stdout=None if settlement is None else _tail(settlement.stdout_tail),
        stderr=None if settlement is None else _tail(settlement.stderr_tail),
        error=code_run_error(fact),
        stopped_at=None
        if stopped is None
        else DashboardCodeRunStopPointView(
            line=stopped.line, text=stopped.text, waiting_for=stopped.waiting_for
        ),
        decision_reason=None if decision is None else decision.reason,
        finish_reason=None if fact.turn is None else fact.turn.finish_reason,
    )


def _request_owned_by(
    fact: InferencePromptRecorded, admission: InferenceAdmission
) -> bool:
    if fact.inference_id is not None:
        return fact.inference_id == admission.origin.operation_id
    return (
        admission.origin.run_id is not None and fact.run_id == admission.origin.run_id
    )


def _turn_view(
    rows: ContextRows, turn: InferenceTurnRecord
) -> DashboardInferenceTurnView:
    return DashboardInferenceTurnView(
        turn=turn.turn,
        requested_at=turn.requested_at,
        completed_at=turn.completed_at,
        duration_ms=turn_duration_ms(turn),
        text=None,
        finish_reason=turn.finish_reason,
        usage=usage_view(turn_calls(turn)),
        code_run=None
        if turn.code_run_id is None
        else DashboardCodeRunRef(
            context_id=rows.context.context_id,
            inference_id=inference_turn_public_id(turn),
            code_run_id=DashboardCodeRunId(str(turn.code_run_id)),
        ),
    )


def _turn_text(positioned: PositionedMessage) -> str | None:
    payload = positioned[2].data
    if not isinstance(
        payload, (CodeRunSubmitted, InferenceEnded, InferenceRequestRecorded)
    ):
        raise TypeError("An Inference turn names its recorded model request")
    if payload.provider_completion is None:
        return None
    completion = ModelCompletion.model_validate(payload.provider_completion)
    return completion.content.strip() or None


__all__ = ["CodeRunQueries", "CodeRunReadPort"]
