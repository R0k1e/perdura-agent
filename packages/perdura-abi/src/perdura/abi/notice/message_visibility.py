"""Whether one canonical Message is an Inbox input, declared beside its presentation.

A `MessagePresentation` answers *how is this Message rendered*. The value
here answers *is it an input of its Context's Inbox, and does it wake the
model*, and the two are parameters of one registration. Nothing in this
module reads state: it is the closed vocabulary a registration states, and
the Runtime distribution owns the functions that apply it to a Context's
committed state.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Annotated, Literal, Protocol, Self, runtime_checkable

from perdura.abi.notice.message import Message
from perdura.primitive.identities import ContextId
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


class MessageVisibilityContext(BaseModel):
    """The Context and committed state a visibility predicate may read.

    Type-boundary rationale: the committed-state model
    (`perdura.kernel.context.state.ContextState`) lives in the Runtime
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
    committed_state: SerializeAsAny[BaseModel]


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
    on the same footing as `PluginMessageGuideDocument.injection_rule`: the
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
class WakePolicyKind(StrEnum):
    """Discriminator for the closed set of wake policies."""

    ALWAYS = "always"
    NEVER = "never"
    CONDITIONAL = "conditional"


class WakeAlways(BaseModel):
    """An input of this Message wakes the model by itself."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WakePolicyKind.ALWAYS] = WakePolicyKind.ALWAYS


class WakeNever(BaseModel):
    """This Message never wakes the model by itself."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WakePolicyKind.NEVER] = WakePolicyKind.NEVER


class WakeWhen(BaseModel):
    """Wake exactly the inputs one named condition selects.

    Evaluated only for an input the Inbox already holds, so it narrows a
    wake and never makes an input of a Message.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[WakePolicyKind.CONDITIONAL] = WakePolicyKind.CONDITIONAL
    condition: MessageVisibilityCondition


WakePolicy = Annotated[
    WakeAlways | WakeNever | WakeWhen,
    Field(discriminator="kind"),
]


class MessageVisibility(BaseModel):
    """Whether one registered Message is an input of its Context, and what it wakes.

    `inbox` states that a committed Message of this name is an input of the
    Context whose store commits it; every other Message is read where it is
    shown, never claimed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    inbox: bool
    wake: WakePolicy
    # Narrows which committed Messages of an Inbox name become inputs.
    admit: MessageVisibilityCondition | None = None


__all__ = [
    "MessageVisibility",
    "MessageVisibilityCondition",
    "MessageVisibilityContext",
    "MessageVisibilityPredicate",
    "WakeAlways",
    "WakeNever",
    "WakePolicy",
    "WakePolicyKind",
    "WakeWhen",
]
