"""Identity and durable dispatch slots for timer-owned shell invocations."""

from hashlib import sha256

from perdura.abi.execution.syscall import (
    EventOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.events import (
    EventSubscriptionStatus,
    SpawnActionSpec,
    SpawnHoldReason,
)
from perdura.abi.tool.handle_ready import ShellInvocationIdentity
from perdura.kernel.context.events.models import (
    EventState,
    EventSubscriptionRecord,
)
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleCancelled,
    ScheduleCancelReason,
    SchedulePhase,
    ScheduleState,
)
from perdura.kernel.context.scheduling.reducer import reduce_schedule_cancelled
from perdura.primitive.identities import ContextId, OperationId

SHELL_INVOCATION = SyscallName("shell.invocation")


def spawn_operation_id(
    context_id: ContextId, origin: EventOperationOrigin
) -> OperationId:
    return OperationId(
        f"handle:shell:{context_id}:{_invocation_key(context_id, origin)}"
    )


def _invocation_key(context_id: ContextId, origin: EventOperationOrigin) -> str:
    return sha256(
        f"{context_id}\0{origin.subscription_id}\0{origin.fired_message_id}".encode()
    ).hexdigest()


def spawn_identity(
    context_id: ContextId, origin: EventOperationOrigin, action: SpawnActionSpec
) -> ShellInvocationIdentity:
    key = _invocation_key(context_id, origin)
    return ShellInvocationIdentity(
        invocation_id=key,
        session_id=f"event-{key}",
        command=action.call.command,
    )


def spawn_request(
    context_id: ContextId, origin: EventOperationOrigin, action: SpawnActionSpec
) -> SyscallRequest:
    return SyscallRequest(
        name=SHELL_INVOCATION,
        result_authority=MessageAuthority.RUNTIME,
        tool_name="shell.spawn",
        arguments={
            "identity": spawn_identity(context_id, origin, action).model_dump(
                mode="json"
            )
        },
    )


def spawn_request_matches(
    subscription: EventSubscriptionRecord,
    context_id: ContextId,
    origin: EventOperationOrigin,
    operation_id: OperationId,
    request: SyscallRequest,
) -> bool:
    action = subscription.subscription.action
    return (
        isinstance(action, SpawnActionSpec)
        and subscription.subscription.owner_context_id == context_id
        and subscription.subscription.subscription_id == origin.subscription_id
        and operation_id == spawn_operation_id(context_id, origin)
        and request == spawn_request(context_id, origin, action)
    )


def retained_spawn_identity(
    events: EventState, operation: OperationRecord
) -> ShellInvocationIdentity | None:
    origin = operation.origin
    if not isinstance(origin, EventOperationOrigin) or operation.run_id is not None:
        return None
    record = events.get(origin.subscription_id)
    if record is None or not spawn_request_matches(
        record, operation.context_id, origin, operation.operation_id, operation.request
    ):
        return None
    action = record.subscription.action
    if isinstance(action, SpawnActionSpec):
        return spawn_identity(operation.context_id, origin, action)
    return None


def spawn_is_claimable(
    subscription: EventSubscriptionRecord, origin: EventOperationOrigin
) -> bool:
    return (
        not subscription.cancelled
        and subscription.spawn_hold is None
        and subscription.active_spawn_operation_id is None
        and subscription.pending_spawn_fire_id == origin.fired_message_id
    )


def spawn_ends_subscription(subscription: EventSubscriptionRecord) -> bool:
    """Whether the invocation settling now is the subscription's last one.

    Its firings are used up and no selected firing waits behind it. A
    subscription its owner cancelled is not exhausted, so it never ends here.
    """

    return (
        subscription.status is EventSubscriptionStatus.EXHAUSTED
        and subscription.pending_spawn_fire_id is None
    )


def spawn_terminal_policy(
    subscription: EventSubscriptionRecord, operation: OperationRecord
) -> tuple[int, SpawnHoldReason | None, bool]:
    """Return the failure streak, hold and owner input decision.

    The last invocation of a subscription that used its firings is always the
    owner's input, a quiet exit included: it reports that the subscription
    ended.
    """
    streak, hold, notify = _spawn_terminal_outcome(subscription, operation)
    return streak, hold, notify or spawn_ends_subscription(subscription)


def _spawn_terminal_outcome(
    subscription: EventSubscriptionRecord, operation: OperationRecord
) -> tuple[int, SpawnHoldReason | None, bool]:
    streak = subscription.spawn_failure_streak
    if operation.outcome is OperationOutcome.OUTCOME_UNKNOWN:
        return streak, SpawnHoldReason.OUTCOME_UNKNOWN, True
    if operation.outcome is OperationOutcome.CANCELLED:
        return streak, None, False
    if operation.outcome is OperationOutcome.SUCCEEDED:
        result = None if operation.result is None else operation.result.value
        if isinstance(result, dict) and result.get("exit_code") == 0:
            return 0, None, False
    streak = min(streak + 1, 3)
    return streak, SpawnHoldReason.CONSECUTIVE_FAILURES if streak == 3 else None, True


def reduce_spawn_operation(
    events: EventState, schedules: ScheduleState, operation: OperationRecord
) -> tuple[EventState, ScheduleState]:
    origin = operation.origin
    if (
        not isinstance(origin, EventOperationOrigin)
        or operation.request.name != SHELL_INVOCATION
    ):
        return events, schedules
    subscription = events.require(origin.subscription_id)
    if operation.run_id is not None or not spawn_request_matches(
        subscription,
        operation.context_id,
        origin,
        operation.operation_id,
        operation.request,
    ):
        raise ValueError("Spawn invocation differs from its subscription registration")
    if operation.phase is OperationPhase.REQUEST_COMMITTED:
        if not spawn_is_claimable(subscription, origin):
            raise ValueError("Spawn invocation has no selected pending occurrence")
        return events.replace(
            subscription.model_copy(
                update={
                    "pending_spawn_fire_id": None,
                    "pending_spawn_fired_at": None,
                    "active_spawn_operation_id": operation.operation_id,
                    "active_spawn_fired_at": subscription.pending_spawn_fired_at,
                }
            )
        ), schedules
    if operation.phase is not OperationPhase.SETTLED:
        return events, schedules
    if subscription.active_spawn_operation_id != operation.operation_id:
        raise ValueError("Spawn terminal does not own the active invocation")
    streak, hold, _notify = spawn_terminal_policy(subscription, operation)
    if hold is not None:
        for schedule in schedules.schedules:
            if (
                schedule.phase is SchedulePhase.PENDING
                and isinstance(schedule.target, EventTimerTarget)
                and schedule.target.subscription_id == origin.subscription_id
            ):
                schedules = reduce_schedule_cancelled(
                    schedules,
                    ScheduleCancelled(
                        schedule_id=schedule.schedule_id,
                        reason=ScheduleCancelReason.OWNER_CANCELLED,
                    ),
                )
    return events.replace(
        subscription.model_copy(
            update={
                "active_spawn_operation_id": None,
                "active_spawn_fired_at": None,
                "pending_spawn_fire_id": subscription.pending_spawn_fire_id
                if hold is None
                else None,
                "pending_spawn_fired_at": subscription.pending_spawn_fired_at
                if hold is None
                else None,
                "spawn_failure_streak": streak,
                "spawn_hold": hold,
            }
        )
    ), schedules
