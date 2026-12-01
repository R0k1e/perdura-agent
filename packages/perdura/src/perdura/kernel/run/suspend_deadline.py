"""The deadline of a timed suspend: registered at the Step's exit, fired once.

`await suspend(timeout=seconds)` parks the Task like a plain suspend and also
registers one durable schedule on the same schedule state every deadline
uses, so the Host's schedule executor fires it after a restart as it fires a
Work deadline. The fire wakes the Task only while the park of that Step still
holds: a Task that something else woke first is not woken again by it.
"""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnRunAudience,
    WakeAlways,
)
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)
from perdura.kernel.context.scheduling.models import (
    FireSchedule,
    RegisterSchedule,
    SchedulePurpose,
    ScheduleState,
    SuspendDeadlineTarget,
)
from perdura.kernel.context.scheduling.reducer import (
    decide_fire_schedule,
    decide_register_schedule,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.run.commands import RecordStepExit, RunWait
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    ScheduleId,
    SchemaVersion,
    StepId,
)
from pydantic import BaseModel, ConfigDict, Field

FIRE_SUSPEND_DEADLINE = CommandName("run.fire_suspend_deadline")
SUSPEND_DEADLINE_REACHED: MessageName = parse_message_name(
    "run.suspend_deadline_reached"
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:context:run"),
)


class SuspendDeadlineReached(BaseModel):
    """A timed suspend's deadline ended the park of the Step that asked for it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    step_id: StepId
    timeout_seconds: float = Field(gt=0)


class SuspendDeadlineReachedProjection(BaseModel):
    """The Agent-visible shape: how long the Step asked to park."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timeout_seconds: float


class SuspendDeadlineReachedPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        del context
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=SuspendDeadlineReached,
            location="run.suspend_deadline.projection",
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(
                SuspendDeadlineReachedProjection(
                    timeout_seconds=payload.timeout_seconds
                )
            )
        )


# Elapsed time is not an event: the deadline wakes the Task in every configuration.
SUSPEND_DEADLINE_REACHED_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="run_id"),
    wake=WakeAlways(),
)


class FireSuspendDeadline(BaseModel):
    """Fire one due suspend deadline."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule_id: ScheduleId
    fired_at: OccurredAt
    schedule_message_id: MessageId
    reached_message_id: MessageId


def suspend_deadline_schedule_id(step_id: StepId) -> ScheduleId:
    return ScheduleId(f"suspend-deadline:{step_id}")


def suspend_deadline_registration(
    command: RecordStepExit,
    schedules: ScheduleState,
) -> tuple[Message, ...]:
    """The schedule a Step's timed suspend registers, or nothing.

    Minted in the Step exit's own batch, beside the fact that parks the Task,
    so a park and its deadline commit together.
    """

    transition = command.transition
    if not isinstance(transition, RunWait) or transition.reason is None:
        return ()
    timeout = transition.reason.timeout_seconds
    if timeout is None:
        return ()
    registered = decide_register_schedule(
        RegisterSchedule(
            schedule_id=suspend_deadline_schedule_id(command.step_id),
            purpose=SchedulePurpose.SUSPEND_DEADLINE,
            due_at=OccurredAt(float(command.occurred_at) + timeout),
            target=SuspendDeadlineTarget(
                run_id=command.run_id,
                step_id=command.step_id,
                timeout_seconds=timeout,
            ),
        ),
        schedules,
    )
    return (
        _message(
            SCHEDULE_REGISTERED,
            _derived_message_id("registered", command.message_id),
            command.occurred_at,
            registered,
            caused_by=command.message_id,
        ),
    )


def decide_fire_suspend_deadline(
    command: FireSuspendDeadline,
    state: ContextState,
) -> tuple[Message, ...]:
    """Fire the schedule, and wake the Task only while that Step's park holds."""

    record = state.schedules.require(command.schedule_id)
    target = record.target
    if not isinstance(target, SuspendDeadlineTarget):
        raise ValueError(
            "run.fire_suspend_deadline requires a SuspendDeadlineTarget; "
            f"schedule_id={command.schedule_id!r}"
        )
    fired = decide_fire_schedule(
        FireSchedule(schedule_id=command.schedule_id, fired_at=command.fired_at),
        state.schedules,
    )
    schedule_message = _message(
        SCHEDULE_FIRED,
        command.schedule_message_id,
        command.fired_at,
        fired,
        caused_by=None,
    )
    return (
        schedule_message,
        _message(
            SUSPEND_DEADLINE_REACHED,
            command.reached_message_id,
            command.fired_at,
            SuspendDeadlineReached(
                run_id=target.run_id,
                step_id=target.step_id,
                timeout_seconds=target.timeout_seconds,
            ),
            caused_by=command.schedule_message_id,
        ),
    )


def suspend_deadline_message_definition(reducer: MessageReducer) -> MessageDefinition:
    return MessageDefinition(
        name=SUSPEND_DEADLINE_REACHED,
        scope=MessageScope.CONTEXT,
        payload=SuspendDeadlineReached,
        schema_version=_SCHEMA_VERSION,
        reducer=reducer,
    )


def suspend_deadline_command_definition() -> CommandDefinition:
    return CommandDefinition(
        name=FIRE_SUSPEND_DEADLINE,
        actor_scope=ActorScope.CONTEXT,
        input_model=FireSuspendDeadline,
        fingerprint_projector=default_fingerprint_projector(FireSuspendDeadline),
        authorizer=_authorize,
        decision=_decide,
        emitted_message_names=(SCHEDULE_FIRED, SUSPEND_DEADLINE_REACHED),
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    del state
    require_closed_frozen_model_instance(
        data, model_type=FireSuspendDeadline, location="run.fire_suspend_deadline"
    )
    return True


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    return decide_fire_suspend_deadline(
        require_closed_frozen_model_instance(
            data, model_type=FireSuspendDeadline, location="run.fire_suspend_deadline"
        ),
        require_closed_frozen_model_instance(
            state, model_type=ContextState, location="run.fire_suspend_deadline.state"
        ),
    )


def _message(
    name: MessageName,
    message_id: MessageId,
    at: OccurredAt,
    data: BaseModel,
    *,
    caused_by: MessageId | None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=_SOURCE,
            at=at,
            caused_by=caused_by,
        ),
        data=data,
    )


def _derived_message_id(role: str, seed: MessageId) -> MessageId:
    digest = sha256(
        bytes(f"perdura.suspend-deadline.v1\x00{role}\x00{seed}", encoding="utf-8")
    ).hexdigest()
    return MessageId(digest)


_SCHEMA_VERSION = SchemaVersion(1)


__all__ = [
    "FIRE_SUSPEND_DEADLINE",
    "SUSPEND_DEADLINE_REACHED",
    "SUSPEND_DEADLINE_REACHED_VISIBILITY",
    "FireSuspendDeadline",
    "SuspendDeadlineReached",
    "SuspendDeadlineReachedPresentation",
    "decide_fire_suspend_deadline",
    "suspend_deadline_command_definition",
    "suspend_deadline_message_definition",
    "suspend_deadline_registration",
    "suspend_deadline_schedule_id",
]
