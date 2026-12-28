"""Tell whether a Context still has work of its own, and why it stopped.

An Inference ends while its background commands, delegated work and timers go
on, and each of them wakes the Agent again. A Context has therefore stopped
only when nothing runs in it and nothing it started can still bring it back.
A trigger that repeats without an end never stops doing so, and a file watch
or a webhook waits for somebody else: these keep no one waiting and are named
as remaining. The read decides nothing: a later message or answer
starts the Context again.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from math import inf
from time import monotonic
from typing import Protocol

import anyio
from perdura.abi.context import ContextExecutionStatus, ContextLifecycle
from perdura.abi.execution.file_write_capture import CapturedFileChange
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import (
    EventSourceKind,
    EventSubscriptionOrigin,
    RuntimeEventSourceSpec,
    TimerCronSource,
    TimerEverySource,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    TimeoutBoundaryError,
    boundary_result,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_receipt_period import ReceiptPeriodFacts
from perdura.app.context_use_cases import ContextResultRuntime
from perdura.app.file_diffs import captured_file_changes
from perdura.app.receipt_sums import ReceiptSums, work_facts
from perdura.contracts.public.context_completion import (
    ContextCompletionView,
    ContextFailureView,
    ContextOpenQuestion,
    ContextRemainingTrigger,
    ContextStop,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MediaMessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.transform import project_agent_interaction_request
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.events.models import HeldSubscription
from perdura.kernel.context.events.subscription_reads import sound_subscriptions
from perdura.kernel.context.idle_rows import awaits_nothing
from perdura.kernel.context.open_code import has_open_code
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    DELEGATION,
    INFERENCE,
    MESSAGE,
    OPERATION,
    active_inference,
    context_of,
    last_ended_turn,
)
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.execution.agent_projection import interaction_request_headline
from perdura.kernel.execution.usage import UsageTally
from perdura.kernel.inbox.claims import find_input
from perdura.kernel.inbox.next_inference import forgotten_work, next_inference
from perdura.kernel.instance.context_provisioning import ContextGoneError
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.rows import RowPage, RowReader, row_key
from perdura.kernel.operation.records import OperationFigures
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.vfs.policy.access_policy import (
    FileOperationDirection,
    file_operation_direction,
)
from perdura.primitive.identities import ContextId, MessageId
from returns.result import Failure, Result


class ContextCompletionApplicationService(Protocol):
    async def observe(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        message_id: MessageId | None = None,
        wait: bool = False,
        until_question: bool = False,
    ) -> Result[ContextCompletionView, BoundaryError]: ...


def _ends_by_itself(source: RuntimeEventSourceSpec) -> bool:
    """Whether a trigger is used up without anybody acting on it."""

    if isinstance(source, TimerEverySource | TimerCronSource):
        return source.max_fires is not None
    return source.kind in {EventSourceKind.TIMER, EventSourceKind.WORK_ITEM}


def _goes_on(trigger: HeldSubscription) -> bool:
    """Whether the Context still waits for a trigger the Agent set."""

    return trigger.origin is EventSubscriptionOrigin.AGENT and _ends_by_itself(
        trigger.source
    )


def _remaining(rows: RowReader) -> tuple[ContextRemainingTrigger, ...]:
    personal = context_of(rows).layer is AgentRole.PERSONAL
    return tuple(
        ContextRemainingTrigger(kind=trigger.source.kind, name=trigger.name)
        for record in sound_subscriptions(rows)
        if (trigger := record.subscription).origin is EventSubscriptionOrigin.AGENT
        and (personal or not _ends_by_itself(trigger.source))
    )


def _holds_own_work(
    rows: RowReader, definitions: EffectiveMessageDefinitionRegistry
) -> bool:
    """Whether something this Context started still runs or will wake it."""

    if context_of(rows).layer is AgentRole.PERSONAL:
        # Personal serves every conversation at once: what it delegated or
        # scheduled for another one says nothing about the turn that ended.
        return has_open_code(rows)
    return (
        not awaits_nothing(rows, waits_for=_goes_on)
        or forgotten_work(rows, definitions) is not None
    )


def _stop(
    rows: RowReader,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    question_open: bool,
    until_question: bool,
) -> ContextStop | None:
    context = context_of(rows)
    if context.lifecycle is ContextLifecycle.CLOSED:
        return ContextStop.CLOSED
    if context.lifecycle is not ContextLifecycle.OPEN:
        return None
    status = context_execution_status(rows)
    if status is ContextExecutionStatus.PAUSED:
        return ContextStop.PAUSED
    latest = last_ended_turn(rows)
    if (
        latest is None
        or active_inference(rows) is not None
        or next_inference(rows, definitions) is not None
    ):
        return None
    if status is ContextExecutionStatus.FAILED:
        return ContextStop.FAILED
    if question_open and until_question:
        return ContextStop.AWAITING_ANSWER
    if _phase(latest) is InferencePhase.CANCELLED:
        return ContextStop.CANCELLED
    return None if _holds_own_work(rows, definitions) else ContextStop.COMPLETED


def _phase(inference: InferenceAdmission) -> InferencePhase | None:
    return None if inference.lifecycle is None else inference.lifecycle.phase


def _failure_view(failure: RunFailure) -> ContextFailureView:
    model = failure.model_failure
    return ContextFailureView(
        category=failure.category.value,
        message=failure.agent_sentence,
        limit=None if failure.limit is None else failure.limit.value,
        provider_category=None
        if model is None or model.category is None
        else model.category.value,
        provider_code=None if model is None else model.code.value,
        cause_type=None if model is None else model.cause_type,
    )


def _failure(rows: RowReader) -> RunFailure | None:
    failed = last_ended_turn(rows)
    if failed is None or failed.lifecycle is None:
        return None
    return failed.lifecycle.failure


def _question(message: PostedCommunicationMessage) -> ContextOpenQuestion:
    content = message.content
    if not isinstance(content, InteractionRequestContent):
        raise ValueError("A pending request is an interaction request")
    request = content.request
    return ContextOpenQuestion(
        message_id=message.message_id,
        channel_id=message.channel_id,
        intent=request.intent,
        title=interaction_request_headline(project_agent_interaction_request(content)),
        body="" if isinstance(request, ApprovalRequest) else request.body,
    )


@dataclass(frozen=True)
class _Evidence:
    period: ReceiptPeriodFacts
    usage: UsageTally
    delegates: tuple[tuple[ContextId, MessageId], ...]
    changes: tuple[CapturedFileChange, ...]
    summary: str | None


def _summary(rows: ContextRows, after: int) -> str | None:
    owner = rows.context.context_id
    sender = row_key(operator_channel_id(owner), context_endpoint_id(owner))
    for _, message in rows.page(
        MESSAGE, RowPage(lookup=("sender", sender), after=after, newest_first=True)
    ):
        match message.content:
            case TextMessageContent(text=text):
                return text
            case MediaMessageContent(caption=caption):
                return caption
    return None


def _beginning(rows: ContextRows, message_id: MessageId | None) -> int:
    """Use the caller's message, or the latest operator request on a plain read."""
    owner = rows.context.context_id
    if message_id is None:
        sender = row_key(operator_channel_id(owner), dashboard_endpoint_id(owner))
        requests = rows.page(
            MESSAGE, RowPage(lookup=("sender", sender), newest_first=True, limit=1)
        )
        if not requests:
            return 0
        message_id = requests[0][1].message_id
    entry = find_input(rows, message_id)
    if entry is not None:
        claim = entry.claimed_by
        if claim is not None and claim.kind is InputClaimKind.INFERENCE:
            number = rows.number(INFERENCE, claim.consumer_id)
            if number is not None:
                return number - 1
        message_id = entry.message_id
    number = rows.number(MESSAGE, str(message_id))
    if number is not None:
        return number
    # An opening is recorded on its admission, without a Channel message.
    openings = rows.keys(INFERENCE, "request", str(message_id))
    if not openings:
        raise LookupError("The requested message does not belong to this Context")
    return openings[0][0] - 1


def _writes(
    rows: ContextRows, claims: tuple[MessageId, ...]
) -> tuple[CapturedFileChange, ...]:
    """Read bodies only for the writes of the selected claims."""
    keys: list[str] = []
    for claim in claims:
        for number, (key,) in rows.keys(OPERATION, "claim", str(claim)):
            figures = rows.found_by(OPERATION, number, "figures")
            if figures is None:
                raise ValueError("A CodeRun operation has no figures")
            name = OperationFigures.model_validate_json(figures).name
            if file_operation_direction(name) is FileOperationDirection.WRITE:
                keys.append(key)
    writes = rows.named(OPERATION, keys)
    return captured_file_changes(writes[key] for key in keys)


def _evidence(rows: ContextRows, message_id: MessageId | None) -> _Evidence:
    after = _beginning(rows, message_id)
    facts = work_facts(rows, after=after)
    period = ReceiptPeriodFacts(
        sums=ReceiptSums.of(facts), named=(), received=(), answered=(), recorded=()
    )
    codes = {fact.code_run_id for fact in facts if fact.code_run_id is not None}
    claims = tuple(
        record.claim_id
        for record in rows.named(CODE_RUN_RECORD, codes).values()
        if record.claim_id is not None
    )
    return _Evidence(
        period=period,
        usage=period.measures.usage(0.0, inf),
        delegates=tuple(
            (item.receiver_context_id, item.request_message_id)
            for _, item in rows.page(DELEGATION, RowPage(after=after))
            if item.code_run_id in codes
        ),
        changes=_writes(rows, claims),
        summary=_summary(rows, after),
    )


class ContextCompletionUseCases:
    def __init__(
        self,
        runtime: ContextResultRuntime,
        definitions: Callable[[ContextId], EffectiveMessageDefinitionRegistry],
    ) -> None:
        self._runtime = runtime
        self._definitions = definitions

    async def _report(
        self,
        call: BoundaryCallContext,
        view: ContextCompletionView,
        message_id: MessageId | None,
    ) -> ContextCompletionView:
        family = {
            view.context_id: await self._runtime.read(
                call, view.context_id, lambda rows: _evidence(rows, message_id)
            )
        }
        pending = list(family[view.context_id].delegates)
        missing: list[ContextId] = []
        for member, request in pending:
            if member in family or member in missing:
                continue
            try:
                family[member] = await self._runtime.read(
                    call, member, partial(_evidence, message_id=request)
                )
            except (ContextGoneError, ContextRuntimeUnavailableError):
                missing.append(member)
                continue
            pending.extend(family[member].delegates)
        own = family[view.context_id]
        usage = UsageTally()
        observed_at = float(self._runtime.command_time())
        active = 0.0
        count = retries = 0
        changes: list[CapturedFileChange] = []
        for evidence in family.values():
            measures = evidence.period.measures
            usage.add_totals(evidence.usage.totals())
            active += measures.seconds(0.0, observed_at)
            count += measures.code_run_count(0.0, inf)
            retries += sum(
                len(calls) - 1 for _, calls in measures.sums.group(None).charges
            )
            changes.extend(evidence.changes)
        spend = usage.spend()
        start, end = own.period.earliest_recorded_at, own.period.latest_recorded_at
        return view.model_copy(
            update={
                "missing_delegates": tuple(missing),
                "own_usage": own.usage.spend().usage,
                "usage": spend.usage,
                "model_calls": spend.model_calls,
                "own_code_run_count": own.period.measures.code_run_count(0.0, inf),
                "code_run_count": count,
                "duration_ms": None
                if start is None or end is None
                else (end - start) * 1000,
                "active_duration_ms": active * 1000,
                "retry_count": retries,
                "changed_files": tuple(changes),
                "summary": own.summary,
            }
        )

    async def observe(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        message_id: MessageId | None = None,
        wait: bool = False,
        until_question: bool = False,
    ) -> Result[ContextCompletionView, BoundaryError]:
        """Where the Context's work stands; ``wait`` returns once it stopped.

        ``until_question`` also stops at an open request to the person, for a
        caller that has nobody to answer it.
        """

        async def current() -> ContextCompletionView:
            async with self._runtime.hold():
                pending = await self._runtime.pending_requests(call, context_id)

                def stands(
                    rows: RowReader,
                ) -> tuple[
                    ContextStop | None,
                    RunFailure | None,
                    tuple[ContextRemainingTrigger, ...],
                ]:
                    return (
                        _stop(
                            rows,
                            self._definitions(context_id),
                            question_open=bool(pending),
                            until_question=until_question,
                        ),
                        _failure(rows),
                        _remaining(rows),
                    )

                stop, failure, remaining = await self._runtime.read(
                    call, context_id, stands
                )
                if stop is not ContextStop.FAILED:
                    failure = None
                view = ContextCompletionView(
                    context_id=context_id,
                    stop=stop,
                    error=None if failure is None else _failure_view(failure),
                    question=_question(pending[0]) if pending else None,
                    remaining=remaining,
                )
                if wait and stop is None:
                    return view
                return await self._report(call, view, message_id)

        if not wait:
            return await boundary_result(current)

        async def stopped() -> ContextCompletionView:
            # Authenticate before subscribing; subscribe before reading so a
            # stop committed in between cannot be missed.
            async with self._runtime.hold():
                await self._runtime.read(call, context_id, context_of)
                subscription = self._runtime.subscribe(context_id)
            try:
                while True:
                    view = await current()
                    if view.stop is not None:
                        return view
                    await subscription.receive()
            finally:
                with anyio.CancelScope(shield=True):
                    await subscription.aclose()

        waited: Result[ContextCompletionView, BoundaryError] | None = None
        deadline = self._runtime.new_deadline()
        with anyio.move_on_after(deadline.remaining_seconds(monotonic())):
            waited = await boundary_result(stopped)
        if waited is None:
            return Failure(
                TimeoutBoundaryError(
                    problem=BoundaryProblem(
                        message="The Context has not stopped within the wait deadline"
                    )
                )
            )
        return waited


__all__ = ["ContextCompletionApplicationService", "ContextCompletionUseCases"]
