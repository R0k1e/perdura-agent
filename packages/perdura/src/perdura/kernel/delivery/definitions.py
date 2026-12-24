"""Job-owned Message and Command definitions for durable delivery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.kernel.communication.messages import ProviderTarget, delivery_provider_name
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    DeliveryRetryTarget,
    FireSchedule,
    RegisterSchedule,
    ScheduleCancelReason,
    SchedulePhase,
    SchedulePurpose,
    ScheduleRecord,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import (
    decide_cancel_schedule,
    decide_fire_schedule,
    decide_register_schedule,
)
from perdura.kernel.delivery.commands import (
    FIRE_RETRY,
    RECORD_OUTCOME,
    START_ATTEMPT,
    FireDeliveryRetry,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
    decide_fire_retry,
    decide_record_outcome,
    decide_start_attempt,
)
from perdura.kernel.delivery.messages import (
    DELIVERY_ABANDONED,
    DELIVERY_ATTEMPTED,
    DELIVERY_FAILED,
    DELIVERY_SUCCEEDED,
    DeliveryAbandoned,
    DeliveryAttempted,
    DeliveryFailed,
    DeliverySucceeded,
)
from perdura.kernel.delivery.models import (
    DeliveryRecord,
    DeliveryState,
)
from perdura.kernel.delivery.reducer import (
    DeliveryTransitionError,
    reduce_delivery_abandoned,
    reduce_delivery_attempted,
    reduce_delivery_failed,
    reduce_delivery_succeeded,
)
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    DeliveryId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel


class DeliveryMessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


type DeliveryDecisionFields = tuple[DeliveryState, ScheduleState]


class DeliveryStateSelector(Protocol):
    def __call__(self, state: BaseModel) -> DeliveryDecisionFields: ...


class DeliveryPolicyResolver(Protocol):
    def __call__(
        self, provider: str, *, state: BaseModel, target: ProviderTarget
    ) -> DeliveryPolicy: ...


def pending_retry(
    schedules: ScheduleState, record: DeliveryRecord
) -> ScheduleRecord | None:
    matches = tuple(
        schedule
        for schedule in schedules.schedules
        if schedule.phase is SchedulePhase.PENDING
        and schedule.purpose is SchedulePurpose.DELIVERY_RETRY
        and isinstance(schedule.target, DeliveryRetryTarget)
        and schedule.target.delivery_id == record.delivery_id
    )
    if len(matches) > 1:
        raise DeliveryTransitionError(
            "delivery.pending_retry: expected at most one pending "
            f"schedule; delivery_id={record.delivery_id!r} count={len(matches)!r}"
        )
    return matches[0] if matches else None


@dataclass(frozen=True)
class DeliveryCommandDependencies:
    state_selector: DeliveryStateSelector
    policy_resolver: DeliveryPolicyResolver


@dataclass(frozen=True)
class _Authorizer:
    selector: DeliveryStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        del data
        self.selector(state)
        return True


@dataclass(frozen=True)
class _Decision:
    input_model: type[BaseModel]
    dependencies: DeliveryCommandDependencies

    def __call__(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location=f"delivery.definitions.decision[{self.input_model.__qualname__}]",
        )
        delivery, schedules = self.dependencies.state_selector(state)
        if isinstance(command, StartDeliveryAttempt):
            policy = _resolve_policy(
                command.delivery_id, delivery, self.dependencies, state
            )
            return decide_start_attempt_batch(command, delivery, schedules, policy)
        if isinstance(command, RecordDeliveryOutcome):
            policy = _resolve_policy(
                command.delivery_id, delivery, self.dependencies, state
            )
            return decide_record_outcome_batch(command, delivery, schedules, policy)
        if isinstance(command, FireDeliveryRetry):
            policy = _resolve_policy(
                command.delivery_id, delivery, self.dependencies, state
            )
            return decide_fire_retry_batch(command, delivery, schedules, policy)
        raise ValueError(
            "delivery.definitions._Decision: unregistered command model; "
            f"model={type(command).__qualname__}"
        )


def _resolve_policy(
    delivery_id: DeliveryId,
    delivery: DeliveryState,
    dependencies: DeliveryCommandDependencies,
    state: BaseModel,
) -> DeliveryPolicy:
    record = delivery.require(delivery_id)
    return dependencies.policy_resolver(
        delivery_provider_name(record.provider_target),
        state=state,
        target=record.provider_target,
    )


def delivery_message_definitions(
    reducer: DeliveryMessageReducer,
) -> tuple[MessageDefinition, ...]:
    payloads = (
        (DELIVERY_ATTEMPTED, DeliveryAttempted),
        (DELIVERY_SUCCEEDED, DeliverySucceeded),
        (DELIVERY_FAILED, DeliveryFailed),
        (DELIVERY_ABANDONED, DeliveryAbandoned),
    )
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=reducer,
        )
        for name, payload in payloads
    )


def delivery_command_definitions(
    dependencies: DeliveryCommandDependencies,
) -> tuple[CommandDefinition, ...]:
    specifications = (
        (START_ATTEMPT, StartDeliveryAttempt, (DELIVERY_ATTEMPTED,)),
        (
            RECORD_OUTCOME,
            RecordDeliveryOutcome,
            (
                DELIVERY_SUCCEEDED,
                DELIVERY_FAILED,
                DELIVERY_ABANDONED,
                SCHEDULE_REGISTERED,
                SCHEDULE_CANCELLED,
            ),
        ),
        (
            FIRE_RETRY,
            FireDeliveryRetry,
            (SCHEDULE_FIRED, DELIVERY_ATTEMPTED),
        ),
    )
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=input_model,
            fingerprint_projector=default_fingerprint_projector(input_model),
            authorizer=_Authorizer(dependencies.state_selector),
            decision=_Decision(input_model, dependencies),
            emitted_message_names=emitted,
        )
        for name, input_model, emitted in specifications
    )


def decide_start_attempt_batch(
    command: StartDeliveryAttempt,
    delivery: DeliveryState,
    schedules: ScheduleState,
    policy: DeliveryPolicy,
) -> tuple[Message, ...]:
    del schedules
    attempted = decide_start_attempt(command, delivery, policy)
    return (
        _message(
            DELIVERY_ATTEMPTED, command.message_id, command.occurred_at, attempted
        ),
    )


def decide_record_outcome_batch(
    command: RecordDeliveryOutcome,
    delivery: DeliveryState,
    schedules: ScheduleState,
    policy: DeliveryPolicy,
) -> tuple[Message, ...]:
    decision = decide_record_outcome(command, delivery, policy)
    if decision.succeeded is not None:
        succeeded = _message(
            DELIVERY_SUCCEEDED,
            command.outcome_message_id,
            command.occurred_at,
            decision.succeeded,
        )
        pending = pending_retry(schedules, delivery.require(command.delivery_id))
        if pending is None:
            if command.companion_message_id is not None:
                raise ValueError(
                    "decide_record_outcome_batch: success without pending retry "
                    "cannot consume companion_message_id"
                )
            return (succeeded,)
        if command.companion_message_id is None:
            raise ValueError(
                "decide_record_outcome_batch: pending retry cancellation requires "
                "companion_message_id"
            )
        cancelled = decide_cancel_schedule(
            CancelSchedule(
                schedule_id=pending.schedule_id,
                reason=ScheduleCancelReason.REQUESTED,
            ),
            schedules,
        )
        return (
            succeeded,
            _message(
                SCHEDULE_CANCELLED,
                command.companion_message_id,
                command.occurred_at,
                cancelled,
            ),
        )
    if decision.failed is None or command.companion_message_id is None:
        raise DeliveryTransitionError(
            "decide_record_outcome_batch: failed decision requires two facts"
        )
    failed = _message(
        DELIVERY_FAILED,
        command.outcome_message_id,
        command.occurred_at,
        decision.failed,
    )
    if decision.retry_registration is not None:
        if command.retry_schedule_id is None:
            raise ValueError(
                "decide_record_outcome_batch: retry requires retry_schedule_id"
            )
        intent = decision.retry_registration
        registered = decide_register_schedule(
            RegisterSchedule(
                schedule_id=command.retry_schedule_id,
                purpose=SchedulePurpose.DELIVERY_RETRY,
                due_at=OccurredAt(command.occurred_at + intent.delay_seconds),
                target=DeliveryRetryTarget(
                    delivery_id=intent.delivery_id,
                    next_attempt=intent.next_attempt,
                ),
            ),
            schedules,
        )
        return (
            failed,
            _message(
                SCHEDULE_REGISTERED,
                command.companion_message_id,
                command.occurred_at,
                registered,
            ),
        )
    if command.retry_schedule_id is not None or decision.abandoned is None:
        raise ValueError(
            "decide_record_outcome_batch: terminal failure cannot register retry"
        )
    return (
        failed,
        _message(
            DELIVERY_ABANDONED,
            command.companion_message_id,
            command.occurred_at,
            decision.abandoned,
        ),
    )


def decide_fire_retry_batch(
    command: FireDeliveryRetry,
    delivery: DeliveryState,
    schedules: ScheduleState,
    policy: DeliveryPolicy,
) -> tuple[Message, ...]:
    schedule = schedules.require(command.schedule_id)
    if not isinstance(schedule.target, DeliveryRetryTarget):
        raise DeliveryTransitionError(
            "decide_fire_retry_batch: schedule target must be DeliveryRetryTarget; "
            f"schedule_id={command.schedule_id!r}"
        )
    if (
        schedule.target.delivery_id != command.delivery_id
        or schedule.target.next_attempt != command.attempt
    ):
        raise DeliveryTransitionError(
            "decide_fire_retry_batch: schedule target does not match command; "
            f"schedule_id={command.schedule_id!r} delivery_id={command.delivery_id!r} "
            f"attempt={command.attempt!r}"
        )
    fired = decide_fire_schedule(
        FireSchedule(schedule_id=command.schedule_id, fired_at=command.fired_at),
        schedules,
    )
    attempted = decide_fire_retry(command, delivery, policy).attempted
    return (
        _message(
            SCHEDULE_FIRED,
            command.schedule_fired_message_id,
            command.fired_at,
            fired,
        ),
        _message(
            DELIVERY_ATTEMPTED,
            command.attempted_message_id,
            command.fired_at,
            attempted,
        ),
    )


def reduce_delivery_message(state: DeliveryState, message: Message) -> DeliveryState:
    if message.meta.name == DELIVERY_ATTEMPTED:
        return reduce_delivery_attempted(state, _payload(message, DeliveryAttempted))
    if message.meta.name == DELIVERY_SUCCEEDED:
        return reduce_delivery_succeeded(state, _payload(message, DeliverySucceeded))
    if message.meta.name == DELIVERY_FAILED:
        return reduce_delivery_failed(state, _payload(message, DeliveryFailed))
    if message.meta.name == DELIVERY_ABANDONED:
        return reduce_delivery_abandoned(
            state, _payload(message, DeliveryAbandoned), at=message.meta.at
        )
    raise DeliveryTransitionError(
        "reduce_delivery_message: unexpected Message; "
        f"message_id={message.meta.id!r} name={message.meta.name!r}"
    )


def _payload[PayloadT: BaseModel](
    message: Message,
    model_type: type[PayloadT],
) -> PayloadT:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=model_type,
        location=f"delivery.definitions.payload[{message.meta.id}]",
    )


def _message(
    name: MessageName,
    message_id: MessageId,
    occurred_at: OccurredAt,
    data: BaseModel,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:job:delivery"),
            ),
            at=occurred_at,
        ),
        data=data,
    )


__all__ = [
    "DeliveryCommandDependencies",
    "DeliveryDecisionFields",
    "DeliveryPolicyResolver",
    "decide_fire_retry_batch",
    "decide_record_outcome_batch",
    "decide_start_attempt_batch",
    "delivery_command_definitions",
    "delivery_message_definitions",
    "pending_retry",
    "reduce_delivery_message",
]
