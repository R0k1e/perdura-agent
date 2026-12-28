"""Pure Agent conversation rendering from canonical mailbox projections."""

from __future__ import annotations

from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentDataPlaneSection,
    AgentPromptWindowPolicy,
    TimezonePolicy,
    TranscriptPresentation,
)
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    MediaRefBlock,
)
from perdura.kernel.execution.agent_observation_fold_replay import retained_observations
from perdura.kernel.execution.agent_prompt_dashboard_assembly import (
    DashboardAssemblyFacts,
)
from perdura.kernel.execution.agent_prompt_media import (
    PromptContentSegment,
    interleaved_user_content,
)
from perdura.kernel.execution.agent_prompt_rendering import (
    render_data_plane_sections,
)
from perdura.kernel.execution.agent_prompt_segments import (
    AgentGenerationTurn,
    ContextPrefix,
    CurrentState,
    StateSegmentForm,
)
from perdura.kernel.execution.agent_prompt_turn_visibility import (
    cleared_before_anchor,
    newest_full_anchor_index,
)
from perdura.kernel.execution.agent_provider_message import (
    NO_OBSERVATION,
    AgentProviderMessage,
    AgentProviderRole,
    ObservationParts,
    append_completion,
    call_precedes,
    joined_message_text,
    replayed_call_messages,
    turn_user_content,
)
from perdura.kernel.execution.transcript_presentation import present_sections
from perdura.primitive.identities import MessageId, StepSeq
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

AGENT_PROMPT_CONTRACT_VERSION = 1
SEGMENT_SEPARATOR = "\n\n"


class ContextSegmentsPrompt(BaseModel):
    """One inference's context, laid out as its five sections.

    The system section is the snapshot's static prompt. ``agent`` is the rest
    of the system section that names this Context; with ``standing`` and
    ``history`` it forms the first user message, followed by the state snapshot and immutable
    tail blocks. The last user message carries this inference's input and notices.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    agent: str = Field(min_length=1)
    standing: str = Field(min_length=1)
    history: str = Field(min_length=1)
    tail: tuple[str | tuple[JsonObject, ...], ...] = ()
    volatile: str = Field(min_length=1)
    # The images this inference's input carries, sent after the volatile text.
    media: tuple[MediaRefBlock, ...] = ()

    @property
    def stable(self) -> str:
        return SEGMENT_SEPARATOR.join((self.agent, self.standing, self.history))

    @property
    def standing_end(self) -> int:
        return len(self.agent) + len(SEGMENT_SEPARATOR) + len(self.standing)


class AgentPromptSnapshot(BaseModel):
    """Immutable structured request facts recorded before Provider inference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    contract_version: int = Field(
        ge=AGENT_PROMPT_CONTRACT_VERSION, le=AGENT_PROMPT_CONTRACT_VERSION
    )
    static_prompt_content: str = Field(min_length=1)
    capability_instruction: str | None = None
    capabilities: tuple[AgentCapability, ...] = ()
    context_prefix: ContextPrefix
    current_state: CurrentState | None
    retained_turns: tuple[AgentGenerationTurn, ...]
    # Whether a live definition/capability change differs from the frozen front.
    # Its actual content travels as state deltas, never as a repeated notice.
    definition_change_pending: bool
    # Empty only on a transcript Step that adds no Requester line.
    current_mailbox_content: str
    # Ordered media blocks the current Step's mailbox carries; empty on a
    # text-only Step.
    current_mailbox_media: tuple[MediaRefBlock, ...] = ()
    current_mailbox_segments: tuple[PromptContentSegment, ...] = ()
    observations_content: str = ""
    observations_media: tuple[MediaRefBlock, ...] = ()
    observation_segments: tuple[PromptContentSegment, ...] = ()
    # True when the observation above was the previous Step's call result
    # rather than the plain observation form; only recorded Step prompts
    # carry True.
    observation_is_call_result: bool
    # The Step this prompt was assembled for, which the state segment's own
    # heading states. A display query without a resolved Step has no index.
    current_step_index: StepSeq | None
    current_inbox_message_ids: tuple[MessageId, ...]
    timezone_policy: TimezonePolicy
    namespace_observation: AgentDataPlaneNamespaceObservation | None
    current_visible_messages: tuple[AgentVisibleMessage, ...] | None
    # The window this assembly ran under, resolved per Step from execution
    # settings. Recorded rather than read back from live settings, which state
    # the current policy and not the one this Step was bounded by. A display
    # query without a resolved Step/window states None.
    window_policy: AgentPromptWindowPolicy | None
    # None when a display query carries no Dashboard-only assembly facts.
    dashboard_assembly: DashboardAssemblyFacts | None
    # An inference's five-section layout; when present it is the whole
    # request after the static prompt.
    context_segments: ContextSegmentsPrompt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def data_plane_sections(self) -> tuple[AgentDataPlaneSection, ...]:
        """The ordered definition and current-state sections."""

        state_sections = (
            () if self.current_state is None else self.current_state.sections
        )
        return (*self.context_prefix.sections, *state_sections)

    @property
    def data_plane_content(self) -> str:
        """Render Provider text from the sole structured section authority."""

        return render_data_plane_sections(self.data_plane_sections)

    @field_validator("current_inbox_message_ids")
    @classmethod
    def _require_unique_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("AgentPromptSnapshot: identity tuple must be unique")
        return value

    @model_validator(mode="after")
    def _require_state_segment_step_index(self) -> AgentPromptSnapshot:
        if self.current_step_index is not None or self.current_state is None:
            return self
        # A Step's state segment is headed by the Step it describes; only an
        # inference outside any Step, which has no window, states it bare.
        needs_step_index = self.current_state.form is StateSegmentForm.CHANGES or (
            bool(self.current_state.sections) and self.window_policy is not None
        )
        if needs_step_index:
            raise ValueError(
                "AgentPromptSnapshot: a Step's state segment, and any CHANGES "
                "form, is headed by the Step it describes, so it requires "
                "current_step_index"
            )
        return self

    @model_validator(mode="after")
    def _require_ordered_unique_retained_turns(self) -> AgentPromptSnapshot:
        indexes = tuple(int(turn.step_index) for turn in self.retained_turns)
        if indexes != tuple(sorted(set(indexes))):
            raise ValueError(
                "AgentPromptSnapshot.retained_turns requires strictly increasing "
                f"StepSeq values; indexes={indexes!r}"
            )
        step_ids = tuple(turn.step_id for turn in self.retained_turns)
        if len(step_ids) != len(set(step_ids)):
            raise ValueError(
                "AgentPromptSnapshot.retained_turns requires unique StepIds; "
                f"step_ids={step_ids!r}"
            )
        return self

    @property
    def provider_messages(self) -> tuple[AgentProviderMessage, ...]:
        """Derive the exact Provider request from structured canonical facts."""

        return render_agent_provider_messages(self)


def render_agent_provider_messages(
    snapshot: AgentPromptSnapshot,
) -> tuple[AgentProviderMessage, ...]:
    """Render the sole Provider-message projection for runtime and Dashboard.

    The definition segment travels with the oldest retained mailbox and the
    state segment with the current one. Mailbox, observations and completions
    replay verbatim. Under a window policy that
    replays retained calls, a retained Step whose successor is the next item
    renders its call, and that successor's recorded observation follows as
    the call's result rather than inside the successor's user message. Raw
    history is bounded by its recorded policy and full-state anchor here.
    """

    messages: list[AgentProviderMessage] = [
        AgentProviderMessage(
            role=AgentProviderRole.SYSTEM,
            content=snapshot.static_prompt_content,
        )
    ]
    segments = snapshot.context_segments
    if segments is not None:
        return (
            *messages,
            AgentProviderMessage(role=AgentProviderRole.USER, content=segments.stable),
            *(
                AgentProviderMessage(role=AgentProviderRole.USER, content=block)
                for block in segments.tail
            ),
            AgentProviderMessage(
                role=AgentProviderRole.USER,
                content=interleaved_user_content(
                    "",
                    (
                        PromptContentSegment(
                            text=segments.volatile, media=segments.media
                        ),
                    ),
                    (),
                    text=segments.volatile,
                    media=segments.media,
                ),
            ),
        )
    presentation = _snapshot_presentation(snapshot)
    definition_text = render_data_plane_sections(
        present_sections(snapshot.context_prefix.sections, presentation)
    )
    state_text = render_state_segment_text(snapshot)
    turns = snapshot.retained_turns
    if snapshot.window_policy is not None and snapshot.current_step_index is not None:
        turns = snapshot.window_policy.retained_turn_window().retain(turns)
    turns = cleared_before_anchor(turns, newest_full_anchor_index(turns))
    current_observation = ObservationParts(
        content=snapshot.observations_content,
        segments=snapshot.observation_segments,
        media=snapshot.observations_media,
    )
    if turns:
        # An item whose recorded observation is its predecessor's call result
        # answers that call right after it, instead of in its user message.
        answered = False
        for position, turn in enumerate(turns):
            observation = _turn_observation(turn, snapshot)
            state_prefix = _retained_turn_state_text(turn, presentation)
            messages.append(
                AgentProviderMessage(
                    role=AgentProviderRole.USER,
                    content=turn_user_content(
                        prefix=(
                            state_prefix
                            if position
                            else joined_message_text(definition_text, state_prefix)
                        ),
                        turn=turn,
                        observation=NO_OBSERVATION if answered else observation,
                    ),
                )
            )
            is_last = position == len(turns) - 1
            answered = (
                snapshot.observation_is_call_result
                if is_last
                else turns[position + 1].observation_is_call_result
            ) and call_precedes(
                turn.completion,
                step_index=turn.step_index,
                next_step_index=(
                    snapshot.current_step_index
                    if is_last
                    else turns[position + 1].step_index
                ),
            )
            if not answered or turn.completion is None:
                append_completion(messages, turn.completion)
                continue
            messages.extend(
                replayed_call_messages(
                    turn.completion,
                    current_observation
                    if is_last
                    else _turn_observation(turns[position + 1], snapshot),
                )
            )
        messages.append(
            AgentProviderMessage(
                role=AgentProviderRole.USER,
                content=_snapshot_user_content(
                    prefix=state_text,
                    snapshot=snapshot,
                    observation=NO_OBSERVATION if answered else current_observation,
                ),
            )
        )
        return tuple(messages)
    messages.append(
        AgentProviderMessage(
            role=AgentProviderRole.USER,
            content=_snapshot_user_content(
                prefix=joined_message_text(definition_text, state_text),
                snapshot=snapshot,
                observation=current_observation,
            ),
        )
    )
    return tuple(messages)


def _snapshot_presentation(snapshot: AgentPromptSnapshot) -> TranscriptPresentation:
    """The presentation this request was assembled under.

    A snapshot without a window policy is a display query. It keeps the
    projecting presentation, which is also what a record written before the
    field existed means.
    """

    policy = snapshot.window_policy
    if policy is None:
        return TranscriptPresentation.STATE_PROJECTING
    return policy.transcript_presentation


def _retained_turn_state_text(
    turn: AgentGenerationTurn,
    presentation: TranscriptPresentation,
) -> str:
    """A retained turn's state text for this request.

    A projecting presentation replays the recorded text verbatim (APPEND-001).
    An ordinary transcript replays that text only when the turn itself was
    recorded as an ordinary transcript. A turn recorded while state was
    projected, including one that does not state a presentation, is withheld
    as a whole. Current goal, API, Skill, model and invocation facts come
    from this Step's typed inputs, not from that withheld notice.
    """

    state = turn.state
    if state is None:
        return ""
    if presentation is not TranscriptPresentation.ORDINARY_TRANSCRIPT:
        return state.rendered_text
    if state.transcript_presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT:
        return state.rendered_text
    return ""


def render_state_segment_text(snapshot: AgentPromptSnapshot) -> str:
    """Render the current state segment for the Provider.

    A projecting FULL segment is `[State @ Step N]`. A projecting CHANGES
    segment is `[State Changes @ Step N]`, and that heading is sent even when
    nothing changed (APPEND-009). An ordinary transcript sends the admitted
    sections with no state, delta or anchor heading. When none are admitted,
    including an empty change, it sends no state text. The same function
    renders the current tail and the text a retained turn records.
    """

    state = snapshot.current_state
    if state is None:
        return ""
    presentation = _snapshot_presentation(snapshot)
    sections = present_sections(state.sections, presentation)
    if presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT:
        if not sections:
            return ""
        return render_data_plane_sections(sections, describe=False)
    if not state.sections and state.form is not StateSegmentForm.CHANGES:
        return ""
    step_index = snapshot.current_step_index
    if step_index is None:
        # An inference outside any Step states the current state as it is.
        body = render_data_plane_sections(sections)
        return f"[State]\n\n{body}" if body else "[State]"
    if state.form is StateSegmentForm.CHANGES:
        heading = f"[State Changes @ Step {int(step_index)}]"
        body = render_data_plane_sections(sections, describe=False)
        return f"{heading}\n\n{body}" if body else heading
    heading = f"[State @ Step {int(step_index)}]"
    body = render_data_plane_sections(sections)
    lead = heading
    return f"{lead}\n\n{body}" if body else lead


def _turn_observation(
    turn: AgentGenerationTurn,
    snapshot: AgentPromptSnapshot,
) -> ObservationParts:
    return ObservationParts(
        *retained_observations(
            turn,
            contract_version=snapshot.contract_version,
            current_step_index=snapshot.current_step_index,
        )
    )


def _snapshot_user_content(
    *,
    prefix: str,
    snapshot: AgentPromptSnapshot,
    observation: ObservationParts,
) -> str | tuple[JsonObject, ...]:
    text = joined_message_text(
        prefix,
        snapshot.current_mailbox_content,
        observation.content,
    )
    return interleaved_user_content(
        prefix,
        snapshot.current_mailbox_segments,
        observation.segments,
        text=text,
        media=(*snapshot.current_mailbox_media, *observation.media),
    )


__all__ = [
    "AGENT_PROMPT_CONTRACT_VERSION",
    "AgentGenerationTurn",
    "AgentPromptSnapshot",
    "AgentProviderMessage",
    "AgentProviderRole",
    "ContextPrefix",
    "ContextSegmentsPrompt",
    "CurrentState",
    "render_agent_provider_messages",
    "render_state_segment_text",
]
