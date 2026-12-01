"""Who one canonical Message is for, declared beside its presentation.

A `MessagePresentation` answers *how is this Message rendered*. The value
here answers *which Tasks' mailboxes does it enter*, and the two are
parameters of one registration. Nothing in this module reads state:
it is the closed vocabulary a registration states, and the Runtime
distribution owns the one function that resolves it against a Job's
committed state.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, Protocol, Self, assert_never, runtime_checkable

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import Message, MessageMeta
from perdura.primitive.identities import ContextId, RunId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializeAsAny,
    model_validator,
)


def _require_normalized(value: str, *, location: str) -> str:
    normalized = value.strip()
    if not normalized or normalized != value:
        raise ValueError(
            f"{location} must be non-empty normalized text; actual={value!r}"
        )
    return value


@runtime_checkable
class AgentVisibleWaitBinding(Protocol):
    """What one Task's wait conditions read of a candidate Message.

    Returns the `{meta, gist}` binding the Task's own mailbox item would
    carry, or `None` when this Task was never shown that Message -- its name
    has no registered presentation, or the presentation's projector produced
    nothing for it. A `cel_condition` matches nothing it is not shown
    (WAIT-VIEW-003-A-MESSAGE-THE-AGENT-WAS-NOT-SHOWN-IS-NOT-MATCHED).
    """

    def __call__(self, meta: MessageMeta, data: object) -> JsonObject | None: ...


class MessageVisibilityContext(BaseModel):
    """The one Task and committed Job state a visibility predicate may read.

    Type-boundary rationale: the committed-state model
    (`perdura.kernel.job.state.JobActorState`) lives in the Runtime
    distribution, which this package must not import. The field is therefore
    the frozen-model supertype here, and exactly one Runtime helper narrows
    it to the concrete type before any predicate reads it.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    context_id: ContextId
    run_id: RunId | None = None
    committed_state: SerializeAsAny[BaseModel]
    # The one input a predicate cannot derive from committed state: what this
    # Task was shown of a candidate Message. `handle_ready_wakes_owner` reads
    # a Work wait's `cel_condition`, and a condition is evaluated over the
    # Agent-visible message, which only the presentation registry can produce
    # (WAIT-VIEW-001). It is a resolver rather than a registry because this
    # package must not import the Runtime distribution the registry lives in.
    # `None` for a context built for a predicate that reads no condition; a
    # predicate that needs it and finds it unset says so by name.
    wait_message_view: AgentVisibleWaitBinding | None = None


@runtime_checkable
class MessageVisibilityPredicate(Protocol):
    """One read-only judgement over a Message and already-committed state."""

    def __call__(
        self,
        message: Message,
        context: MessageVisibilityContext,
    ) -> bool: ...


class MessageVisibilityCondition(BaseModel):
    """One named predicate, stated so a reader need not execute it.

    `rule` is the author's static statement of what the predicate decides,
    on the same footing as `MessageGuideContribution.injection_rule`: the
    answer is computed per Message against live state and cannot be written
    down, while the question can, and a bare callable says nothing a reader
    can act on.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    predicate: MessageVisibilityPredicate
    rule: str

    @model_validator(mode="after")
    def _require_rule(self) -> Self:
        _require_normalized(self.rule, location="MessageVisibilityCondition.rule")
        return self


@unique
class MessageAudienceKind(StrEnum):
    """Discriminator for the closed set of ways a Message names its Tasks."""

    OWN_RUN = "own_run"
    OWNER_CONTEXT = "owner_context"
    OPERATION_ORIGIN_RUN = "operation_origin_run"
    DELIVERY_ORIGIN_RUN = "delivery_origin_run"
    CHANNEL_MEMBERS = "channel_members"
    CONTEXT_BROADCAST = "context_broadcast"
    NO_RUN = "no_run"


class OwnRunAudience(BaseModel):
    """The Task this Message is about, named by a declared payload field."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageAudienceKind.OWN_RUN] = MessageAudienceKind.OWN_RUN
    field: str = Field(min_length=1)


class OwnerContextAudience(BaseModel):
    """The Task that owns the thing this Message is about."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageAudienceKind.OWNER_CONTEXT] = MessageAudienceKind.OWNER_CONTEXT
    field: str = Field(min_length=1)


class OperationOriginRunAudience(BaseModel):
    """The Task whose Step issued the Operation this payload names.

    The one audience no payload field can express: the answer is the
    recorded `OperationRecord`'s origin, never a value the producing code
    could have restated (`a-tool-result-belongs-to-the-task-that-called-it`).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageAudienceKind.OPERATION_ORIGIN_RUN] = (
        MessageAudienceKind.OPERATION_ORIGIN_RUN
    )
    operation_field: str = Field(min_length=1)


class DeliveryOriginRunAudience(BaseModel):
    """The Task that originated the communication Message being delivered."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageAudienceKind.DELIVERY_ORIGIN_RUN] = (
        MessageAudienceKind.DELIVERY_ORIGIN_RUN
    )
    delivery_field: str = Field(min_length=1)


class ChannelMemberAudience(BaseModel):
    """Every Task whose endpoint is a member of the declared Channel."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageAudienceKind.CHANNEL_MEMBERS] = (
        MessageAudienceKind.CHANNEL_MEMBERS
    )
    channel_field: str = Field(min_length=1)


class ContextBroadcastAudience(BaseModel):
    """Every Task in the Job, deliberately."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageAudienceKind.CONTEXT_BROADCAST] = (
        MessageAudienceKind.CONTEXT_BROADCAST
    )


class NoRunAudience(BaseModel):
    """No Task: this projection exists for a Job-scope reader.

    The member most at risk of becoming a silent default, and so the one that
    carries a required reason. "No Task receives this" is a claim about the
    system; an unexplained `NoRunAudience()` would be a shrug.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageAudienceKind.NO_RUN] = MessageAudienceKind.NO_RUN
    reason: str

    @model_validator(mode="after")
    def _require_reason(self) -> Self:
        _require_normalized(self.reason, location="NoRunAudience.reason")
        return self


MessageAudience = Annotated[
    OwnRunAudience
    | OwnerContextAudience
    | OperationOriginRunAudience
    | DeliveryOriginRunAudience
    | ChannelMemberAudience
    | ContextBroadcastAudience
    | NoRunAudience,
    Field(discriminator="kind"),
]


@unique
class WakePolicyKind(StrEnum):
    """Discriminator for the closed set of wake policies."""

    ALWAYS = "always"
    NEVER = "never"
    CONDITIONAL = "conditional"


class WakeAlways(BaseModel):
    """An eligible delivery of this Message is an independent wake event."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WakePolicyKind.ALWAYS] = WakePolicyKind.ALWAYS


class WakeNever(BaseModel):
    """Inbox context only: this Message never runs a Step by itself."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WakePolicyKind.NEVER] = WakePolicyKind.NEVER


class WakeWhen(BaseModel):
    """Wake exactly the deliveries one named condition selects.

    Evaluated only for a (Message, Task) pair the audience already admitted,
    so it narrows a wake and can never grant one to a Task with no delivery.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WakePolicyKind.CONDITIONAL] = WakePolicyKind.CONDITIONAL
    condition: MessageVisibilityCondition


WakePolicy = Annotated[
    WakeAlways | WakeNever | WakeWhen,
    Field(discriminator="kind"),
]


@unique
class LanePolicyKind(StrEnum):
    """Discriminator for the closed set of lane derivations."""

    FIXED = "fixed"
    PRODUCING_STEP = "producing_step"


class FixedLane(BaseModel):
    """This Message always belongs to one lane."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[LanePolicyKind.FIXED] = LanePolicyKind.FIXED
    mode: StepMode = StepMode.NORMAL


class ProducingStepLane(BaseModel):
    """This Message belongs to the lane of the Step that produced it.

    A declaration is per Message name, and a failure's lane is not a property
    of its name; the declaration therefore names the relation -- the Step this
    payload field identifies -- and the resolver reads that Step's mode.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[LanePolicyKind.PRODUCING_STEP] = LanePolicyKind.PRODUCING_STEP
    step_field: str = Field(min_length=1)


LanePolicy = Annotated[
    FixedLane | ProducingStepLane,
    Field(discriminator="kind"),
]


class MessageVisibility(BaseModel):
    """Who one registered Message is for, and what a delivery of it does."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    audience: MessageAudience
    wake: WakePolicy
    # Runs only after the audience matched, so it narrows and never widens.
    admit: MessageVisibilityCondition | None = None
    lane: LanePolicy = FixedLane()


def declared_payload_fields(visibility: MessageVisibility) -> tuple[str, ...]:
    """Every payload attribute name this declaration reads.

    Registration checks these against the target definition's payload model,
    so a misspelled field fails where the registry closes rather than inside
    a Job command transaction.
    """

    fields: list[str] = []
    audience = visibility.audience
    match audience:
        case OwnRunAudience() | OwnerContextAudience():
            fields.append(audience.field)
        case OperationOriginRunAudience():
            fields.append(audience.operation_field)
        case DeliveryOriginRunAudience():
            fields.append(audience.delivery_field)
        case ChannelMemberAudience():
            fields.append(audience.channel_field)
        case ContextBroadcastAudience() | NoRunAudience():
            pass
        case _:
            assert_never(audience)
    lane = visibility.lane
    match lane:
        case FixedLane():
            pass
        case ProducingStepLane():
            fields.append(lane.step_field)
        case _:
            assert_never(lane)
    return tuple(fields)


__all__ = [
    "AgentVisibleWaitBinding",
    "ChannelMemberAudience",
    "ContextBroadcastAudience",
    "DeliveryOriginRunAudience",
    "FixedLane",
    "LanePolicy",
    "LanePolicyKind",
    "MessageAudience",
    "MessageAudienceKind",
    "MessageVisibility",
    "MessageVisibilityCondition",
    "MessageVisibilityContext",
    "MessageVisibilityPredicate",
    "NoRunAudience",
    "OperationOriginRunAudience",
    "OwnRunAudience",
    "OwnerContextAudience",
    "ProducingStepLane",
    "WakeAlways",
    "WakeNever",
    "WakePolicy",
    "WakePolicyKind",
    "WakeWhen",
]
