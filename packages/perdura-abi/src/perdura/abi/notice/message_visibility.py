"""Who a package says a Message of its own is for, as v0.1.4 let it say.

The Host writes every Message itself and sends none that a package defines,
and no build ever did. What a package states here is checked and kept with its
other declarations at installation, so a package written for v0.1.4 installs
unchanged. It selects no reader and wakes no Agent.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, Protocol, Self, runtime_checkable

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
    nothing for it. A `cel_condition` matches nothing it is not shown.
    """

    def __call__(self, meta: MessageMeta, data: object) -> JsonObject | None: ...


class MessageVisibilityContext(BaseModel):
    """The one Task and committed Job state a visibility predicate may read.

    Type-boundary rationale: the state of a Context lives in the Runtime
    distribution, which this package must not import, so the field is the
    frozen-model supertype.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    context_id: ContextId
    run_id: RunId | None = None
    committed_state: SerializeAsAny[BaseModel]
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
    recorded Operation's origin, never a value the producing code could have
    restated.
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
