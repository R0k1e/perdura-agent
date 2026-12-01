"""The compact per-Step projection of one recorded Agent prompt.

The Step's request Message records its Provider input. The static definition
front is stored once per definition digest in `ContextState.prompt_definitions`;
request Messages and per-Step records refer to that digest. This module keeps
the compact facts read at Step boundaries and derives them with one function.
Query, export and Dashboard readers resolve retained request content and the
shared definition front through their owning stores.

Two leaves resist the schema-closure rule and are needed at every Step
boundary rather than on a query: a retained turn's own namespace observation
and state sections (`state_context`, measured at 217 to 8,851 bytes per turn),
which the next prompt must replay for every visible turn, and the Step's exact
visible mailbox (`visible_messages`, measured at 346 bytes), which the
directive builder reuses instead of re-running the Transform. Both carry an
explicit `ExternalProtocolData` marker, the same escape
`SyscallRequest.arguments` already uses, and each reader validates the one
bounded piece it reads.

`derive_step_prompt_record` derives current facts from the recorded snapshot.
"""

from __future__ import annotations

from hashlib import sha256
from typing import Annotated

from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    TimezonePolicy,
    TranscriptPresentation,
)
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.notice.message_transform import AgentVisibleMessage, MediaRefBlock
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    render_state_segment_text,
)
from perdura.kernel.execution.agent_prompt_cache import (
    AgentPromptCachePrefix,
    agent_prompt_cache_prefix,
)
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_segments import (
    RetainedDefinitionSegment,
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.observation_deltas import text_size
from perdura.kernel.execution.prompt_composition import (
    prompt_composition_texts,
    provider_messages_text,
)
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import MessageId, StepId
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)

_MEDIA_DIGEST_PREFIX_LENGTH = 16

_VISIBLE_MESSAGES_ADAPTER = TypeAdapter(tuple[AgentVisibleMessage, ...])

_VisibleMailbox = Annotated[
    JsonValue,
    ExternalProtocolData(protocol="agent.visible-mailbox"),
]
_RetainedStateContext = Annotated[
    JsonValue,
    ExternalProtocolData(protocol="agent.retained-state-context"),
]


class RetainedStateContext(BaseModel):
    """The two parts of a turn's state segment the closure rule refuses.

    `AgentDataPlaneNamespaceObservation` carries a Handle's open `identity`
    and `AgentDataPlaneSection.kind` is an open alias, so neither can be a
    typed field of `JobActorState`. They are carried as this one marked
    object, decoded by whichever reader needs them, and they are what a later
    Step replays for a visible retained turn and diffs a CHANGES segment
    against.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    namespace_observation: AgentDataPlaneNamespaceObservation
    sections: tuple[AgentDataPlaneSection, ...] = ()


_RETAINED_STATE_CONTEXT_ADAPTER = TypeAdapter(RetainedStateContext)


class PromptBlockSize(BaseModel):
    """One prompt block's size, as the durable form of `text_size`'s answer.

    `text_size` stays the one function that measures a block; this is that
    measurement written down. `measurement` hands it back in the shape the
    delta arithmetic already speaks.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    characters: int = Field(ge=0)
    utf8_bytes: int = Field(ge=0)

    @classmethod
    def of(cls, value: str) -> PromptBlockSize:
        measured = text_size(value)
        return cls(characters=measured.characters, utf8_bytes=measured.utf8_bytes)


class StepPromptSizes(BaseModel):
    """The six block sizes of one prompt, plus the Code History characters.

    Exactly the figures the context-budget admission, the characters-per-token
    fold and the observability composition observation read. `provider_messages`
    sizes the rendered Provider conversation, which is what a Provider counted
    tokens against; `code_history_section_characters` is the compaction
    target's own recorded length.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    static_prompt: PromptBlockSize
    data_plane: PromptBlockSize
    retained_history: PromptBlockSize
    current_mailbox: PromptBlockSize
    control_plane: PromptBlockSize
    provider_messages: PromptBlockSize
    code_history_section_characters: int = Field(ge=0)


class StepPromptTurn(BaseModel):
    """The Step's own turn body, as a later Step replays it.

    Everything `AgentGenerationTurn` carries for this Step except the static
    front, which is the same 157 KB value for every turn of a cycle and is
    read from ContextState.prompt_definitions by definition digest instead.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Empty only on a transcript Step that added no Requester line.
    mailbox_content: str
    mailbox_media: tuple[MediaRefBlock, ...] = ()
    mailbox_segments: tuple[PromptContentSegment, ...] = ()
    observations_content: str = ""
    observations_media: tuple[MediaRefBlock, ...] = ()
    observation_segments: tuple[PromptContentSegment, ...] = ()
    # True when the observation is the previous Step's call result; False on
    # every turn recorded before call results existed.
    observation_is_call_result: bool = False
    # The Step's own state segment, split by what the closure rule admits:
    # the exact text it sent and the form that text had are closed, and the
    # observation and sections a later CHANGES segment diffs against are the
    # one marked object. All three are `None` together exactly when the Step
    # recorded no retainable state segment.
    state_rendered_text: str | None
    state_form: StateSegmentForm | None
    state_context: _RetainedStateContext

    @model_validator(mode="after")
    def _require_complete_state_capture(self) -> StepPromptTurn:
        present = (
            self.state_rendered_text is not None,
            self.state_form is not None,
            self.state_context is not None,
        )
        if any(present) and not all(present):
            raise ValueError(
                "StepPromptTurn state capture must be complete or explicitly absent"
            )
        return self

    @property
    def state_segment(self) -> RetainedStateSegment | None:
        """This Step's own recorded state segment, reassembled."""

        if self.state_rendered_text is None or self.state_context is None:
            return None
        return _STATE_SEGMENTS.of(self, self._decoded_state_segment)

    def _decoded_state_segment(self) -> RetainedStateSegment:
        text = self.state_rendered_text
        form = self.state_form
        if text is None or form is None:
            raise ValueError(
                "StepPromptTurn state capture requires its recorded text and form"
            )
        context = _RETAINED_STATE_CONTEXT_ADAPTER.validate_python(self.state_context)
        return RetainedStateSegment(
            rendered_text=text,
            namespace_observation=context.namespace_observation,
            sections=context.sections,
            form=form,
        )


# A turn is immutable, so its decoded segment is decoded once per live turn.
_STATE_SEGMENTS: DerivedIndex[StepPromptTurn, RetainedStateSegment] = DerivedIndex()


class StepPromptRecord(BaseModel):
    """One Step's prompt, as Job current state keeps it.

    It carries no retained turns: the window is the previous Steps' own
    records, which its reader already holds. It carries no static front, no
    whole snapshot and no measured input tokens -- the tokens stay on the
    operation's result, their one authority, and the characters-per-token fold
    reads characters here and tokens there.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    contract_version: int = Field(
        ge=AGENT_PROMPT_CONTRACT_VERSION, le=AGENT_PROMPT_CONTRACT_VERSION
    )
    inbox_message_ids: tuple[MessageId, ...] = ()
    visible_messages: _VisibleMailbox
    timezone_policy: TimezonePolicy
    turn: StepPromptTurn
    # 16-hex prefixes of every media block of the whole prompt this Step sent,
    # its own and every retained turn's, sorted and deduplicated.
    media_digests: tuple[str, ...] = ()
    sizes: StepPromptSizes
    # Names the static front stored once in ContextState.prompt_definitions,
    # so readers resolve the same body by its definition digest.
    definition_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    cache_prefix: AgentPromptCachePrefix | None = None
    # The one window-policy fact that changes how this Step's prompt renders
    # beyond its recorded window: whether its retained calls were replayed.
    replay_retained_calls: bool
    # Absent on a record written before the projection withdrawal. That record
    # projected state; it is not an ordinary transcript.
    transcript_presentation: TranscriptPresentation = (
        TranscriptPresentation.STATE_PROJECTING
    )

    @field_validator("visible_messages")
    @classmethod
    def _require_visible_mailbox(cls, value: JsonValue) -> JsonValue:
        if value is None:
            raise ValueError(
                "StepPromptRecord.visible_messages requires its recorded mailbox"
            )
        _VISIBLE_MESSAGES_ADAPTER.validate_python(value)
        return value

    @property
    def recorded_visible_messages(self) -> tuple[AgentVisibleMessage, ...]:
        """This Step's exact recorded mailbox, including an empty tuple."""

        if self.visible_messages is None:
            raise ValueError(
                "StepPromptRecord.visible_messages requires its recorded mailbox"
            )
        return _VISIBLE_MESSAGES_ADAPTER.validate_python(self.visible_messages)


def derive_step_prompt_record(
    snapshot: AgentPromptSnapshot,
    *,
    step_id: StepId,
) -> StepPromptRecord:
    """Project one recorded prompt into the record current state keeps.

    The sole derivation: the producer calls it on the snapshot it built for
    this Step. `step_id` is the Step the snapshot was assembled
    for, which the snapshot states as an index rather than an identity.
    """

    visible_messages = snapshot.current_visible_messages
    if visible_messages is None:
        raise ValueError(
            "derive_step_prompt_record requires current_visible_messages capture"
        )
    policy = snapshot.window_policy
    if policy is None:
        raise ValueError("derive_step_prompt_record requires window_policy capture")
    state = recorded_state_segment(snapshot)
    if state is None:
        raise ValueError("derive_step_prompt_record requires retainable state capture")
    definition = recorded_definition_segment(snapshot)
    if definition is None:
        raise ValueError("derive_step_prompt_record requires context_prefix capture")
    digest = definition_segment_digest(definition)
    if digest is None:
        raise ValueError("derive_step_prompt_record requires a definition digest")
    composition = prompt_composition_texts(snapshot)
    return StepPromptRecord(
        step_id=step_id,
        contract_version=snapshot.contract_version,
        inbox_message_ids=snapshot.current_inbox_message_ids,
        visible_messages=_dumped_visible_messages(visible_messages),
        timezone_policy=snapshot.timezone_policy,
        turn=StepPromptTurn(
            mailbox_content=snapshot.current_mailbox_content,
            mailbox_media=snapshot.current_mailbox_media,
            mailbox_segments=snapshot.current_mailbox_segments,
            observations_content=snapshot.observations_content,
            observations_media=snapshot.observations_media,
            observation_segments=snapshot.observation_segments,
            observation_is_call_result=snapshot.observation_is_call_result,
            state_rendered_text=state.rendered_text,
            state_form=state.form,
            state_context=_dumped_state_context(state),
        ),
        media_digests=prompt_media_digests(snapshot),
        sizes=StepPromptSizes(
            static_prompt=PromptBlockSize.of(composition.static_prompt),
            data_plane=PromptBlockSize.of(composition.data_plane),
            retained_history=PromptBlockSize.of(composition.retained_history),
            current_mailbox=PromptBlockSize.of(composition.current_mailbox),
            control_plane=PromptBlockSize.of(composition.control_plane),
            provider_messages=PromptBlockSize.of(provider_messages_text(snapshot)),
            code_history_section_characters=_code_history_section_characters(snapshot),
        ),
        definition_digest=digest,
        cache_prefix=agent_prompt_cache_prefix(snapshot),
        replay_retained_calls=policy.replay_retained_calls,
        transcript_presentation=policy.transcript_presentation,
    )


def definition_segment_digest(
    definition: RetainedDefinitionSegment | None,
) -> str | None:
    """Name one static front, so a reader can state which one it resolved."""

    if definition is None:
        return None
    canonical = definition.model_dump_json()
    return sha256(canonical.encode("utf-8")).hexdigest()


def _dumped_state_context(state: RetainedStateSegment) -> JsonValue:
    return RetainedStateContext(
        namespace_observation=state.namespace_observation,
        sections=state.sections,
    ).model_dump(mode="json")


def _dumped_visible_messages(messages: tuple[AgentVisibleMessage, ...]) -> JsonValue:
    return [message.model_dump(mode="json") for message in messages]


def prompt_media_digests(snapshot: AgentPromptSnapshot) -> tuple[str, ...]:
    """The 16-hex media prefixes this prompt's context still references.

    Its own mailbox and observation media plus every retained turn's, which is
    exactly the set a later Step's context can still need to reconstruct.
    """

    digests = {
        block.sha256[:_MEDIA_DIGEST_PREFIX_LENGTH]
        for block in _prompt_media_blocks(snapshot)
    }
    return tuple(sorted(digests))


def _prompt_media_blocks(
    snapshot: AgentPromptSnapshot,
) -> tuple[MediaRefBlock, ...]:
    return (
        *snapshot.current_mailbox_media,
        *snapshot.observations_media,
        *(
            block
            for turn in snapshot.retained_turns
            for block in (*turn.mailbox_media, *turn.observations_media)
        ),
    )


def _code_history_section_characters(snapshot: AgentPromptSnapshot) -> int:
    for section in snapshot.data_plane_sections:
        if section.kind == AgentDataPlaneSectionKind.CODE_HISTORY:
            return len(section.body)
    return 0


def recorded_definition_segment(
    snapshot: AgentPromptSnapshot,
) -> RetainedDefinitionSegment:
    """This Step's own recorded front of the prompt (APPEND-012).

    Every current snapshot carries the static prompt and its Context prefix.
    """

    if snapshot.context_prefix is None:
        raise ValueError("recorded_definition_segment requires context_prefix capture")
    return RetainedDefinitionSegment(
        static_prompt_content=snapshot.static_prompt_content,
        capability_instruction=snapshot.capability_instruction,
        capabilities=snapshot.capabilities,
        sections=snapshot.context_prefix.sections,
        transcript_presentation=_recorded_presentation(snapshot),
    )


def recorded_state_segment(
    snapshot: AgentPromptSnapshot,
) -> RetainedStateSegment | None:
    """This Step's own recorded state segment, whatever its form, or `None`.

    Filled for a CHANGES segment exactly as for a FULL one (APPEND-001),
    independent of window membership or of any other Step -- this per-Step
    filling never itself decides whether the segment is shown; the visibility
    rule `render_agent_prompt` applies on every admission (APPEND-002) does
    that once the window and the anchor are known.

    Display-only query snapshots may omit a state or namespace, and their
    reconstructed FULL state carries no recorded `full_reason`. Such snapshots
    cannot produce a committed prompt record. A CHANGES form keeps the
    `full_sections` recorded with it.
    """

    state = snapshot.current_state
    if state is None or snapshot.namespace_observation is None:
        return None
    if state.form is StateSegmentForm.FULL:
        if state.full_reason is None:
            return None
        full_sections = state.sections
    else:
        full_sections = state.full_sections
    return RetainedStateSegment(
        rendered_text=render_state_segment_text(snapshot),
        namespace_observation=snapshot.namespace_observation,
        transcript_presentation=_recorded_presentation(snapshot),
        sections=full_sections,
        form=state.form,
    )


def recorded_state_for_prompt(
    record: StepPromptRecord,
) -> RetainedStateSegment | None:
    """This prompt's state segment, stamped with the presentation that sent it.

    The turn stores the text, the form and the baseline. The presentation
    lives on the prompt record. A record written before that field, and a
    segment read without this stamp, mean state-projecting.
    """

    segment = record.turn.state_segment
    if segment is None:
        return None
    if segment.transcript_presentation is record.transcript_presentation:
        return segment
    return segment.model_copy(
        update={"transcript_presentation": record.transcript_presentation}
    )


def _recorded_presentation(snapshot: AgentPromptSnapshot) -> TranscriptPresentation:
    """The presentation a snapshot's window recorded, or state-projecting.

    A display query has no window policy. That absence is the same fact as a
    record written before the field existed.
    """

    policy = snapshot.window_policy
    if policy is None:
        return TranscriptPresentation.STATE_PROJECTING
    return policy.transcript_presentation


__all__ = [
    "PromptBlockSize",
    "RetainedStateContext",
    "StepPromptRecord",
    "StepPromptSizes",
    "StepPromptTurn",
    "definition_segment_digest",
    "derive_step_prompt_record",
    "prompt_media_digests",
    "recorded_definition_segment",
    "recorded_state_for_prompt",
    "recorded_state_segment",
]
