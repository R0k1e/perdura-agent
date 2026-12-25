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

from time import monotonic
from typing import Protocol

import anyio
from perdura.abi.context import ContextExecutionStatus, ContextLifecycle
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.plugin.events import (
    EventSourceKind,
    EventSubscription,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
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
from perdura.app.context_delegation import idle_work_reminder
from perdura.app.context_use_cases import ContextResultRuntime
from perdura.contracts.public.context_completion import (
    ContextCompletionView,
    ContextFailureView,
    ContextOpenQuestion,
    ContextRemainingTrigger,
    ContextStop,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.transform import project_agent_interaction_request
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.events.pending_firings import dispatchable_firings
from perdura.kernel.context.execution_input import holds_waking_input
from perdura.kernel.context.inference_reading import historical_runs
from perdura.kernel.context.run_attention import run_needing_attention
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.models import DeliveryPhase
from perdura.kernel.execution.agent_projection import interaction_request_headline
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.identities import ContextId
from returns.result import Failure, Result

_SETTLED_DELIVERIES = frozenset({DeliveryPhase.SUCCEEDED, DeliveryPhase.ABANDONED})


class ContextCompletionRuntime(ContextResultRuntime, Protocol):
    def definitions(
        self, context_id: ContextId
    ) -> EffectiveMessageDefinitionRegistry: ...


class ContextCompletionApplicationService(Protocol):
    async def observe(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        wait: bool = False,
        until_question: bool = False,
    ) -> Result[ContextCompletionView, BoundaryError]: ...


def _latest_inference(state: ContextState) -> InferenceAdmission | None:
    """The latest Inference that did work; Maintenance only tends the context."""

    return next(
        (
            item
            for item in reversed(state.code_runs.admissions)
            if item.lifecycle is not None and not item.maintenance
        ),
        None,
    )


def _ends_by_itself(source: RuntimeEventSourceSpec) -> bool:
    """Whether a trigger is used up without anybody acting on it."""

    if isinstance(source, TimerEverySource | TimerCronSource):
        return source.max_fires is not None
    return source.kind in {EventSourceKind.TIMER, EventSourceKind.WORK_ITEM}


def _own_triggers(state: ContextState) -> tuple[EventSubscription, ...]:
    return tuple(
        record.subscription
        for record in state.events.subscriptions
        if record.status is EventSubscriptionStatus.ACTIVE
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
    )


def _remaining(state: ContextState) -> tuple[ContextRemainingTrigger, ...]:
    return tuple(
        ContextRemainingTrigger(kind=trigger.source.kind, name=trigger.name)
        for trigger in _own_triggers(state)
        if state.record.layer is AgentRole.PERSONAL
        or not _ends_by_itself(trigger.source)
    )


def _holds_own_work(state: ContextState) -> bool:
    """Whether something this Context started still runs or will wake it."""

    if state.code_runs.pending:
        return True
    if state.record.layer is AgentRole.PERSONAL:
        # Personal serves every conversation at once: what it delegated or
        # scheduled for another one says nothing about the turn that ended.
        return False
    return (
        bool(dispatchable_firings(state))
        or any(delegation.outcome is None for delegation in state.delegations)
        or any(_ends_by_itself(trigger.source) for trigger in _own_triggers(state))
        or any(
            operation.phase is not OperationPhase.SETTLED
            for operation in state.current_operations.operations
        )
        or any(
            delivery.phase not in _SETTLED_DELIVERIES
            for delivery in state.delivery.deliveries
        )
        or idle_work_reminder(state) is not None
    )


def _stop(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    question_open: bool,
    until_question: bool,
) -> ContextStop | None:
    lifecycle = state.record.lifecycle
    if lifecycle is ContextLifecycle.CLOSED:
        return ContextStop.CLOSED
    if lifecycle is not ContextLifecycle.OPEN:
        return None
    status = context_execution_status(state)
    if status is ContextExecutionStatus.PAUSED:
        return ContextStop.PAUSED
    latest = _latest_inference(state)
    if (
        status is ContextExecutionStatus.WORKING
        or state.code_runs.active_inference() is not None
        or (latest is None and not historical_runs(state))
        or holds_waking_input(state, definitions)
    ):
        return None
    if status is ContextExecutionStatus.FAILED:
        return ContextStop.FAILED
    if question_open and until_question:
        return ContextStop.AWAITING_ANSWER
    if (
        latest is not None
        and latest.lifecycle is not None
        and latest.lifecycle.phase is InferencePhase.CANCELLED
    ):
        return ContextStop.CANCELLED
    waits_for_answer = question_open and state.record.layer is not AgentRole.PERSONAL
    if waits_for_answer or _holds_own_work(state):
        return None
    return ContextStop.COMPLETED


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


def _failure(state: ContextState) -> RunFailure | None:
    run = run_needing_attention(state)
    if run is not None:
        return run.error
    latest = _latest_inference(state)
    if latest is None or latest.lifecycle is None:
        return None
    return latest.lifecycle.failure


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


class ContextCompletionUseCases:
    def __init__(self, runtime: ContextCompletionRuntime) -> None:
        self._runtime = runtime

    async def observe(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        wait: bool = False,
        until_question: bool = False,
    ) -> Result[ContextCompletionView, BoundaryError]:
        """Where the Context's work stands; ``wait`` returns once it stopped.

        ``until_question`` also stops at an open request to the person, for a
        caller that has nobody to answer it.
        """

        async def current() -> ContextCompletionView:
            async with self._runtime.hold():
                state = await self._runtime.snapshot(call, context_id)
                pending = await self._runtime.pending_requests(call, state)
                stop = _stop(
                    state,
                    self._runtime.definitions(context_id),
                    question_open=bool(pending),
                    until_question=until_question,
                )
            failure = _failure(state) if stop is ContextStop.FAILED else None
            return ContextCompletionView(
                context_id=context_id,
                stop=stop,
                error=None if failure is None else _failure_view(failure),
                question=_question(pending[0]) if pending else None,
                remaining=_remaining(state),
            )

        if not wait:
            return await boundary_result(current)

        async def stopped() -> ContextCompletionView:
            # Authenticate before subscribing; subscribe before reading so a
            # stop committed in between cannot be missed.
            async with self._runtime.hold():
                await self._runtime.snapshot(call, context_id)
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
