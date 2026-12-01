"""Explicit Data Plane regions used by the Agent prompt snapshot."""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Self

from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    TranscriptPresentation,
)
from perdura.abi.notice.message_transform import MediaRefBlock
from perdura.abi.plugin.provider import ModelCompletion
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.primitive.identities import StepId, StepSeq
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)


def _dump_omitting_projecting_presentation(
    dumped: object,
    presentation: TranscriptPresentation,
) -> dict[str, object]:
    """Serialize a segment as it did before presentation was recorded.

    A state-projecting segment, including one loaded from a record that does
    not state a presentation, omits the field. An ordinary segment states
    ``ordinary_transcript``.
    """

    if not isinstance(dumped, dict):
        raise TypeError(
            f"a retained segment dump is a mapping; actual={type(dumped).__name__}"
        )
    fields = {str(key): value for key, value in dumped.items()}
    if presentation is TranscriptPresentation.STATE_PROJECTING:
        fields.pop("transcript_presentation", None)
    return fields


class ContextPrefix(BaseModel):
    """The once-per-request Data Plane definition prefix."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sections: tuple[AgentDataPlaneSection, ...] = ()


class RetainedDefinitionSegment(BaseModel):
    """The front of the prompt as it stood at the last floor advance (APPEND-012).

    Carried on the oldest retained turn's own `AgentGenerationTurn.definition`
    -- the turn at the current floor, which is by construction the same
    physical Step across an entire cycle and only ever a different Step right
    after a jump. `render_agent_prompt` reuses these fields verbatim in place
    of rebuilding them from live Data Plane state whenever a retained turn
    carries one, so the system message and the definition segment of the
    first retained user message are byte-identical on every Step of a cycle,
    and a contribution, Skill or Plugin activation that lands mid-cycle
    changes neither: the front absorbs it only at the next floor advance,
    when a fresh `RetainedDefinitionSegment` is captured from what is then
    live.

    ``transcript_presentation`` is the presentation that produced this front.
    A record that does not state it was written while state was projected.
    That default is omitted from the serialized segment, so a projecting
    front keeps the digest it had before the field existed.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    static_prompt_content: str = Field(min_length=1)
    capability_instruction: str | None = None
    capabilities: tuple[AgentCapability, ...] = ()
    sections: tuple[AgentDataPlaneSection, ...] = ()
    transcript_presentation: TranscriptPresentation = (
        TranscriptPresentation.STATE_PROJECTING
    )

    @model_serializer(mode="wrap")
    def _omit_projecting_presentation(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        return _dump_omitting_projecting_presentation(
            handler(self), self.transcript_presentation
        )


@unique
class StateSegmentForm(StrEnum):
    """Which of the two shapes one Step's state segment takes (PROMPT-TAIL-007).

    ``FULL`` renders every state section.
    ``CHANGES`` renders an index of every current public name followed by
    what changed since the anchor.
    """

    FULL = "full"
    CHANGES = "changes"


@unique
class FullStateReason(StrEnum):
    """Why one Step's state segment is FULL rather than CHANGES.

    ``NO_ANCHOR`` names a Step whose window carries no retained turn whose
    own segment's form is FULL. That is Step 0 and a window jump. The
    renderer decides it, and only when admission passed no ``full_required``.
    ``INTERRUPTED_NAMESPACE`` names the first prompt after a process
    replacement whose generation is not the namespace head. The state segment
    then carries the actual current bindings rather than a delta.
    """

    NO_ANCHOR = "no_anchor"
    INTERRUPTED_NAMESPACE = "interrupted_namespace"


class RetainedStateSegment(BaseModel):
    """One retained turn's own state segment, exactly as it was sent.

    Carried on ``AgentGenerationTurn.state`` (PROMPT-TAIL-010) for a Step
    whose own recorded segment had a form, whatever that form was
    (APPEND-001) -- the type is no longer named for FULL alone and no longer
    lets a present segment be mistaken for one. ``rendered_text`` is the
    exact heading-and-body text that Step's own request carried, replayed
    verbatim by a later retained turn. ``form`` is that Step's own segment
    form, which anchor selection (APPEND-003) reads instead of inferring FULL
    from presence. ``namespace_observation`` is that Step's complete
    namespace observation, always full regardless of form, exactly like
    ``AgentPromptSnapshot.namespace_observation``; ``sections`` is that
    Step's complete non-namespace STATE sections (Memory
    Index), also always full regardless of form -- sourced from
    ``CurrentState.full_sections`` for a CHANGES segment, and from
    ``CurrentState.sections`` for a FULL one, where the two already coincide.
    A later CHANGES segment diffs against these two fields on the
    immediately previous retained turn (APPEND-008), never against
    whatever that turn's own ``rendered_text`` happened to show.

    ``transcript_presentation`` is the presentation that produced
    ``rendered_text``. The prompt record is its durable copy; a segment
    decoded without that stamp, and a record that does not state one, mean
    state-projecting. The default is omitted from a serialized segment.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    rendered_text: str = ""
    namespace_observation: AgentDataPlaneNamespaceObservation
    sections: tuple[AgentDataPlaneSection, ...] = ()
    form: StateSegmentForm
    transcript_presentation: TranscriptPresentation = (
        TranscriptPresentation.STATE_PROJECTING
    )

    @model_serializer(mode="wrap")
    def _omit_projecting_presentation(
        self, handler: SerializerFunctionWrapHandler
    ) -> dict[str, object]:
        return _dump_omitting_projecting_presentation(
            handler(self), self.transcript_presentation
        )


class AgentGenerationTurn(BaseModel):
    """One retained historical mailbox plus its optional exact generation.

    It sits beside the two segment carriers it holds -- it is, in
    effect, a third carrier of the same kind, and keeping the three together
    is what let the anchor/visibility scan (`agent_prompt_turn_visibility.py`)
    depend on this module alone rather than on `agent_prompt.py`, which would
    otherwise import back from the module it calls into.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    step_index: StepSeq
    # Empty only on a transcript turn that added no Requester line.
    mailbox_content: str
    # Ordered media blocks that turn's exact recorded mailbox carried, in the
    # same order `build_data_plane_sections`/`render_mailbox` observed them.
    # Empty for every text-only turn -- the overwhelming majority.
    mailbox_media: tuple[MediaRefBlock, ...] = ()
    mailbox_segments: tuple[PromptContentSegment, ...] = ()
    observations_content: str = ""
    observations_media: tuple[MediaRefBlock, ...] = ()
    observation_segments: tuple[PromptContentSegment, ...] = ()
    # True when this Step's recorded observation is the previous Step's call
    # result (`render_call_result`), which is what lets that call be replayed
    # right before it. False for a plain observation.
    observation_is_call_result: bool = False
    completion: ModelCompletion | None
    # This Step's own recorded state segment (PROMPT-TAIL-010), whatever form
    # it had (APPEND-001). None when this window clears the segment.
    # Carried so a later retained turn is both
    # replayable verbatim (`state.rendered_text`) and usable as the anchor
    # `render_agent_prompt`'s own scan selects by form (APPEND-003) or as the
    # diff base a CHANGES segment computes against, unconditionally the
    # immediately previous retained turn (APPEND-008).
    state: RetainedStateSegment | None = None
    # This Step's own recorded front of the prompt -- the system message and
    # the definition segment -- carried so a later Step whose floor has not
    # advanced can reuse the oldest retained turn's own recording verbatim
    # instead of rebuilding it from live Data Plane state (APPEND-012).
    # None until the window's floor resolves its deduplicated front.
    definition: RetainedDefinitionSegment | None = None


class CurrentState(BaseModel):
    """The latest Data Plane state, carried once before current input."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sections: tuple[AgentDataPlaneSection, ...] = ()
    step_index: StepSeq | None = None
    form: StateSegmentForm
    # Live FULL segments carry a reason; display projections may carry None.
    full_reason: FullStateReason | None = None
    # The complete current non-namespace STATE sections (Memory Index)
    # this Step computed, independent of what `sections` renders. Equal to
    # `sections` for a FULL segment; for a CHANGES segment it is the full set
    # `sections` would have been before filtering to only what changed
    # (APPEND-008/009). Carried so a later Step's CHANGES segment has a
    # complete, accurate baseline to diff Memory-Index-by-path rows against
    # -- the previous retained turn's own
    # recorded `rendered_text`/`sections` alone would not do, because a
    # CHANGES turn omits a section that has not changed since *its own*
    # previous Step, which is not the same as "unchanged since forever".
    # The baseline can be empty when no non-namespace state section exists.
    full_sections: tuple[AgentDataPlaneSection, ...]

    @model_validator(mode="after")
    def _state_has_a_step(self) -> Self:
        if (
            self.sections or self.form is StateSegmentForm.CHANGES
        ) and self.step_index is None:
            raise ValueError(
                "CurrentState: non-empty state sections, or a CHANGES form "
                "that renders its heading even with none, require "
                "current_step_index"
            )
        return self

    @model_validator(mode="after")
    def _full_reason_is_exclusive_to_full(self) -> Self:
        if self.form is StateSegmentForm.CHANGES and self.full_reason is not None:
            raise ValueError(
                "CurrentState: a CHANGES segment must not carry full_reason"
            )
        return self


__all__ = [
    "AgentGenerationTurn",
    "ContextPrefix",
    "CurrentState",
    "FullStateReason",
    "RetainedDefinitionSegment",
    "RetainedStateSegment",
    "StateSegmentForm",
]
