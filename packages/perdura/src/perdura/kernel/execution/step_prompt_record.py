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

from typing import Annotated

from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    TimezonePolicy,
    TranscriptPresentation,
)
from perdura.abi.notice.message import ExternalProtocolData
from perdura.abi.notice.message_transform import AgentVisibleMessage, MediaRefBlock
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
)
from perdura.kernel.execution.agent_prompt_cache import (
    AgentPromptCachePrefix,
)
from perdura.kernel.execution.agent_prompt_media import PromptContentSegment
from perdura.kernel.execution.agent_prompt_segments import (
    RetainedStateSegment,
    StateSegmentForm,
)
from perdura.kernel.execution.observation_deltas import text_size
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


__all__ = [
    "PromptBlockSize",
    "RetainedStateContext",
    "StepPromptRecord",
    "StepPromptSizes",
    "StepPromptTurn",
]
