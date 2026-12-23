"""Authorized reads of CodeRuns, Inference turns and the namespace they leave."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Callable, Mapping
from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.provider import ModelCompletion
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result,
)
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import (
    code_run_count,
    code_run_fact,
    code_run_sources,
    inference_code_runs,
    require_code_run,
    source_number,
)
from perdura.app.code_run_views import (
    code_run_error,
    code_run_view,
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
from perdura.app.step_code_runs import (
    step_detail,
    step_prompt,
    step_turns,
)
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunDetailView,
    DashboardCodeRunId,
    DashboardCodeRunPage,
    DashboardCodeRunPromptView,
    DashboardCodeRunRef,
    DashboardCodeRunStopPointView,
    DashboardCodeRunView,
    DashboardNamespaceView,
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
from perdura.kernel.context.code_run_definitions import (
    CodeRunSubmitted,
    InferenceEnded,
    InferenceRequestRecorded,
)
from perdura.kernel.context.code_run_state import (
    OUTPUT_TAIL_CHARS,
    InferenceAdmission,
    InferenceTurnRecord,
    inference_turn_public_id,
)
from perdura.kernel.context.inference_prompt_record import (
    INFERENCE_PROMPT_RECORDED,
    InferencePromptRecorded,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import turn_duration_ms
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.message_log import MessageTimeKey, PositionedMessage
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
)
from returns.result import Result

# A retained historical naming request may have been recorded just after its
# Inference settled.
_NAMING_GRACE_SECONDS = 30.0
_REQUEST_SCAN = 50


class CodeRunReadPort(Protocol):
    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...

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


class CodeRunApplicationService(Protocol):
    async def list_code_runs(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        inference_id: InferenceAddress | None = None,
        after: int | None = None,
        limit: int = 100,
    ) -> Result[DashboardCodeRunPage, BoundaryError]: ...

    async def detail(
        self, call: BoundaryCallContext, context_id: ContextId, code_run_id: str
    ) -> Result[DashboardCodeRunDetailView, BoundaryError]: ...

    async def prompt(
        self, call: BoundaryCallContext, context_id: ContextId, code_run_id: str
    ) -> Result[DashboardCodeRunPromptView, BoundaryError]: ...

    async def namespace(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardNamespaceView, BoundaryError]: ...

    async def turns(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        *,
        after: int | None = None,
        limit: int = 50,
    ) -> Result[DashboardInferenceTurnPage, BoundaryError]: ...

    async def requests(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        *,
        before: MessageId | None = None,
        limit: int = 50,
    ) -> Result[DashboardInferenceRequestPage, BoundaryError]: ...

    async def request(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        request_id: MessageId,
    ) -> Result[DashboardInferenceRequestView, BoundaryError]: ...


def _require_limit(limit: int) -> None:
    if not 1 <= limit <= 500:
        raise ValueError("A page limit must be between 1 and 500")


class CodeRunQueries:
    def __init__(
        self, port: CodeRunReadPort, *, clock: Callable[[], OccurredAt]
    ) -> None:
        self._port = port
        self._clock = clock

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
            state = await self._port.snapshot(call, context_id)
            return await to_thread.run_sync(
                partial(_code_run_page, state, inference_id, after, limit)
            )

        return await boundary_result(read)

    async def detail(
        self, call: BoundaryCallContext, context_id: ContextId, code_run_id: str
    ) -> Result[DashboardCodeRunDetailView, BoundaryError]:
        async def read() -> DashboardCodeRunDetailView:
            state = await self._port.snapshot(call, context_id)
            fact = require_code_run(state, code_run_id)
            view = code_run_view(state, fact)
            cursor = encode_message_log_cursor(state.log_position)
            if fact.step is not None:
                return step_detail(
                    state, fact.step, view, cursor=cursor, observed_at=self._clock()
                )
            return _detail(
                fact,
                view,
                code=await self._submitted_code(call, context_id, fact),
                cursor=cursor,
                observed_at=self._clock(),
            )

        return await boundary_result(read)

    async def _submitted_code(
        self, call: BoundaryCallContext, context_id: ContextId, fact: CodeRunFact
    ) -> str:
        identity = fact.submitted_message_id
        submitted = (await self._port.messages(call, context_id, (identity,)))[identity]
        payload = submitted[2].data
        if not isinstance(payload, CodeRunSubmitted):
            raise TypeError(f"CodeRun {fact.code_run_id} names no submission")
        return payload.canonical_code

    async def prompt(
        self, call: BoundaryCallContext, context_id: ContextId, code_run_id: str
    ) -> Result[DashboardCodeRunPromptView, BoundaryError]:
        async def read() -> DashboardCodeRunPromptView:
            state = await self._port.snapshot(call, context_id)
            fact = require_code_run(state, code_run_id)
            return DashboardCodeRunPromptView(
                context_id=context_id,
                code_run_id=DashboardCodeRunId(code_run_id),
                messages=await self._turn_prompt(call, context_id, fact.turn)
                if fact.step is None
                else await to_thread.run_sync(partial(step_prompt, state, fact.step)),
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
            state = await self._port.snapshot(call, context_id)
            address = state.code_runs.canonical_inference_address(inference_id)
            admission = state.code_runs.inference_for_public_id(address)
            if admission is not None and admission.lifecycle is not None:
                admitted_at = admission.admitted_at
                settled_at = admission.lifecycle.settled_at
            else:
                run = run_by_id(state, RunId(str(address)))
                admitted_at = run.admitted_at
                settled_at = run.settled_at
            key = None
            if before is not None:
                position, _, message = await self._request(
                    call, context_id, address, before, admission
                )
                key = MessageTimeKey(occurred_at=message.meta.at, sequence=position)
            elif settled_at is not None:
                # Later requests belong to later Inferences.
                key = MessageTimeKey(
                    occurred_at=OccurredAt(float(settled_at) + _NAMING_GRACE_SECONDS),
                    sequence=LogPosition(max(1, int(state.log_position))),
                )
            refs: list[DashboardInferenceRequestRef] = []
            while len(refs) <= limit:
                page = await self._port.named_messages(
                    call,
                    context_id,
                    INFERENCE_PROMPT_RECORDED,
                    high_water=state.log_position,
                    before=key,
                    not_before=admitted_at,
                    limit=_REQUEST_SCAN,
                )
                refs.extend(
                    request_ref(item)
                    for item in page
                    if _request_owned_by(recorded_prompt(item), address, admission)
                )
                if len(page) < _REQUEST_SCAN:
                    break
                position, _, message = page[-1]
                key = MessageTimeKey(occurred_at=message.meta.at, sequence=position)
            return DashboardInferenceRequestPage(
                context_id=context_id,
                inference_id=address,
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
            state = await self._port.snapshot(call, context_id)
            address = state.code_runs.canonical_inference_address(inference_id)
            admission = state.code_runs.inference_for_public_id(address)
            return request_view(
                await self._request(call, context_id, address, request_id, admission),
                inference_id=address,
            )

        return await boundary_result(read)

    async def _request(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        request_id: MessageId,
        admission: InferenceAdmission | None,
    ) -> PositionedMessage:
        found = (await self._port.messages(call, context_id, (request_id,))).get(
            request_id
        )
        if (
            found is None
            or not isinstance(found[2].data, InferencePromptRecorded)
            or not _request_owned_by(found[2].data, inference_id, admission)
        ):
            raise LookupError("This Inference recorded no such request")
        return found

    async def namespace(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardNamespaceView, BoundaryError]:
        async def read() -> DashboardNamespaceView:
            state = await self._port.snapshot(call, context_id)
            return await to_thread.run_sync(
                partial(namespace_view, state, self._clock())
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
            state = await self._port.snapshot(call, context_id)
            address = state.code_runs.canonical_inference_address(inference_id)
            admission = state.code_runs.inference_for_public_id(address)
            recorded = (
                state.code_runs.turns_of(address)
                if admission is None
                else state.code_runs.turns_for_inference(admission.origin.operation_id)
            )
            if (admission is None or admission.lifecycle is None) and run_by_id(
                state, RunId(str(address))
            ).step_ids:
                turns = step_turns(state, RunId(str(address)))
            else:
                turns = tuple(_turn_view(state, turn) for turn in recorded)
            start = bisect_right(
                turns, -1 if after is None else after, key=lambda item: item.turn
            )
            page = turns[start : start + limit]
            if recorded:
                page = await self._with_text(
                    call, context_id, recorded[start : start + limit], page
                )
            return DashboardInferenceTurnPage(
                context_id=context_id,
                inference_id=address,
                cursor=encode_message_log_cursor(state.log_position),
                observed_at=self._clock(),
                items=page,
                next_after=page[-1].turn if start + len(page) < len(turns) else None,
            )

        return await boundary_result(read)

    async def _with_text(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        recorded: tuple[InferenceTurnRecord, ...],
        views: tuple[DashboardInferenceTurnView, ...],
    ) -> tuple[DashboardInferenceTurnView, ...]:
        messages = await self._port.messages(
            call, context_id, tuple(turn.message_id for turn in recorded)
        )
        return tuple(
            view.model_copy(update={"text": _turn_text(messages[turn.message_id])})
            for turn, view in zip(recorded, views, strict=True)
        )


def _code_run_page(
    state: ContextState,
    inference_id: InferenceAddress | None,
    after: int | None,
    limit: int,
) -> DashboardCodeRunPage:
    floor = -1 if after is None else after
    if inference_id is None:
        sources = code_run_sources(state)
        start = bisect_right(
            sources, floor, key=lambda source: source_number(state, source)
        )
        selected = tuple(
            code_run_fact(state, source) for source in sources[start : start + limit]
        )
        total = code_run_count(state)
    else:
        inference_id = state.code_runs.canonical_inference_address(inference_id)
        facts = inference_code_runs(state, inference_id)
        start = bisect_right(facts, floor, key=lambda fact: fact.number)
        selected = facts[start : start + limit]
        total = len(facts)
    return DashboardCodeRunPage(
        context_id=state.record.context_id,
        inference_id=inference_id,
        items=tuple(code_run_view(state, fact) for fact in selected),
        total=total,
        next_after=selected[-1].number if start + len(selected) < total else None,
    )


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
    fact: InferencePromptRecorded,
    inference_id: InferenceAddress,
    admission: InferenceAdmission | None,
) -> bool:
    if admission is None:
        return fact.run_id == RunId(str(inference_id))
    if fact.inference_id is not None:
        return fact.inference_id == admission.origin.operation_id
    return (
        admission.origin.run_id is not None and fact.run_id == admission.origin.run_id
    )


def _turn_view(
    state: ContextState, turn: InferenceTurnRecord
) -> DashboardInferenceTurnView:
    return DashboardInferenceTurnView(
        turn=turn.turn,
        requested_at=turn.requested_at,
        completed_at=turn.completed_at,
        duration_ms=turn_duration_ms(turn),
        text=None,
        finish_reason=turn.finish_reason,
        usage=usage_view(turn.model_id, turn.usage),
        code_run=None
        if turn.code_run_id is None
        else DashboardCodeRunRef(
            context_id=state.record.context_id,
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


__all__ = ["CodeRunApplicationService", "CodeRunQueries", "CodeRunReadPort"]
