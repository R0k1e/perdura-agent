"""Which components of the runtime this run holds, as one closed named configuration.

The switches below are not independent inputs. `AblationLevel` is the only
configuration input a caller may state, and each component switch is read
from the one row of `_LEVEL_SWITCHES` that configuration names, so a
combination no row contains -- two components withdrawn at once, say -- is
unrepresentable rather than merely rejected. The two non-component switches
are reachable only through `ResearchSubAblation`, which refuses to exist
without a recorded reason.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Self

from perdura.abi.notice.agent_context import TranscriptPresentation
from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class AblationLevel(StrEnum):
    """The named configurations a run may hold.

    FULL is the complete runtime. Every other configuration withdraws exactly
    one component of it: N the persistent namespace, L the retrievable
    execution record, W the work lifecycle with its event wake, and PI the
    automatic projection of runtime state. PI also leaves the retained-turn
    window unbounded. That bound remains the component switch; the transcript
    presentation is derived from the configuration and is not another switch.
    """

    FULL = "full"
    MINUS_N = "minus_n"
    MINUS_L = "minus_l"
    MINUS_W = "minus_w"
    MINUS_PI = "minus_pi"


_FULL_SWITCHES: dict[str, bool] = {
    "namespace_persistence": True,
    "past_is_retrievable": True,
    "commitment_authority": True,
    "event_wake": True,
    "context_bounded": True,
}

# One row per named configuration, and nothing else: every row is a
# configuration the comparison measures, and each differs from FULL in one
# component.
_LEVEL_SWITCHES: dict[AblationLevel, dict[str, bool]] = {
    AblationLevel.FULL: dict(_FULL_SWITCHES),
    AblationLevel.MINUS_N: {**_FULL_SWITCHES, "namespace_persistence": False},
    AblationLevel.MINUS_L: {**_FULL_SWITCHES, "past_is_retrievable": False},
    AblationLevel.MINUS_W: {
        **_FULL_SWITCHES,
        "commitment_authority": False,
        "event_wake": False,
    },
    AblationLevel.MINUS_PI: {**_FULL_SWITCHES, "context_bounded": False},
}

LADDER_SWITCH_NAMES: tuple[str, ...] = tuple(sorted(_FULL_SWITCHES))
NON_LADDER_SWITCH_NAMES: tuple[str, ...] = ("effect_settlement", "guide")


class ResearchSubAblation(BaseModel, frozen=True, extra="forbid"):
    """One recorded withdrawal of a non-component capability.

    Every switch defaults to the shipped behaviour, so a value of this type that
    withdraws nothing carries a reason for no change; the validator refuses it
    rather than letting an empty override sit in a run manifest.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    effect_settlement: bool = True
    guide: bool = True
    reason: str = Field(min_length=1)

    @model_validator(mode="after")
    def _require_a_withdrawal(self) -> Self:
        if self.effect_settlement and self.guide:
            raise ValueError(
                "ResearchSubAblation: an override must withdraw at least one "
                "non-ladder capability; "
                f"switches={NON_LADDER_SWITCH_NAMES!r}"
            )
        return self


class AblationPolicy(BaseModel, frozen=True, extra="forbid"):
    """The frozen configuration one run holds for its whole lifetime."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    level: AblationLevel = AblationLevel.FULL
    research: ResearchSubAblation | None = None

    @model_validator(mode="after")
    def _research_is_held_at_the_complete_runtime(self) -> Self:
        if self.research is not None and self.level is not AblationLevel.FULL:
            raise ValueError(
                "AblationPolicy: a research sub-ablation is held at "
                f"{AblationLevel.FULL.value!r}; level={self.level.value!r}"
            )
        return self

    @property
    def namespace_persistence(self) -> bool:
        """Whether one Task's Steps share one Python execution residency."""

        return _LEVEL_SWITCHES[self.level]["namespace_persistence"]

    @property
    def past_is_retrievable(self) -> bool:
        """Whether what leaves the retained-turn window can be read back."""

        return _LEVEL_SWITCHES[self.level]["past_is_retrievable"]

    @property
    def commitment_authority(self) -> bool:
        """Whether a Task holds WorkItems it must discharge."""

        return _LEVEL_SWITCHES[self.level]["commitment_authority"]

    @property
    def context_bounded(self) -> bool:
        """Whether the retained-turn window is bounded and jumps at its bound."""

        return _LEVEL_SWITCHES[self.level]["context_bounded"]

    @property
    def transcript_presentation(self) -> TranscriptPresentation:
        """The one presentation this configuration's transcript uses.

        Only ``minus_pi`` withdraws the automatic state directory. Every other
        configuration keeps projecting it. The choice is not a switch in
        ``switch_states`` and is not a ladder rung a caller can set alone.
        """

        if self.level is AblationLevel.MINUS_PI:
            return TranscriptPresentation.ORDINARY_TRANSCRIPT
        return TranscriptPresentation.STATE_PROJECTING

    @property
    def effect_settlement(self) -> bool:
        """Whether a restart settles a still-executing operation as unknown."""

        return True if self.research is None else self.research.effect_settlement

    @property
    def guide(self) -> bool:
        """Whether the guide stage contributes to an Agent-visible Message."""

        return True if self.research is None else self.research.guide

    @property
    def event_wake(self) -> bool:
        """Whether an event -- a ready Handle, a firing, a wait outcome -- wakes a Task.

        It belongs to the work lifecycle and leaves with it: without it a Task
        is woken by a Requester's message alone.
        """

        return _LEVEL_SWITCHES[self.level]["event_wake"]

    @property
    def research_reason(self) -> str | None:
        """The recorded reason for a non-ladder withdrawal, when there is one."""

        return None if self.research is None else self.research.reason

    def switch_states(self) -> dict[str, bool]:
        """Every switch resolved, component switches first, for recording and comparison."""

        return {
            "namespace_persistence": self.namespace_persistence,
            "past_is_retrievable": self.past_is_retrievable,
            "commitment_authority": self.commitment_authority,
            "event_wake": self.event_wake,
            "context_bounded": self.context_bounded,
            "effect_settlement": self.effect_settlement,
            "guide": self.guide,
        }


__all__ = [
    "LADDER_SWITCH_NAMES",
    "NON_LADDER_SWITCH_NAMES",
    "AblationLevel",
    "AblationPolicy",
    "ResearchSubAblation",
]
