"""Versioned title and instructions edits on the sole Context command authority.

A title is display metadata: a title-only change reaches no Agent, and an
automatic title -- the one a Context's first Run's naming inference
proposes -- is refused once the Context has a title of any source. An
instructions revision is an appended fact that names the previous text and
wakes the Agent once.
"""

from typing import Self

from perdura.abi.context import ContextTitleSource
from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CHANGE_CONTEXT_METADATA = CommandName("context.change_metadata")
CONTEXT_METADATA_CHANGED = parse_message_name("context.metadata_changed")
_RETIRED_KEYS = {"goal": "instructions", "previous_goal": "previous_instructions"}


class ContextMetadataChanged(InputFact):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1)
    title_source: ContextTitleSource = ContextTitleSource.UNKNOWN
    # Title-only facts capture the current instructions, which can be empty
    # before a named workspace receives any. Revision requests stay nonblank.
    instructions: str | None = None
    previous_instructions: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_retired_goal(cls, data: object) -> object:
        # Facts recorded while a Context had a goal name the text `goal` and
        # the revised text `previous_goal`.
        if not isinstance(data, dict) or not _RETIRED_KEYS.keys() & data.keys():
            return data
        recorded = dict(data)
        return {_RETIRED_KEYS.get(key, key): value for key, value in recorded.items()}

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(kind=RequestSourceKind.OWN)


class ChangeContextMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1)
    # Who proposes the title: a person (MANUAL) or the naming inference
    # (AUTO). Read only when a title is supplied.
    title_source: ContextTitleSource = ContextTitleSource.MANUAL
    instructions: str | None = Field(default=None, min_length=1)
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource

    @model_validator(mode="after")
    def _require_metadata_intent(self) -> Self:
        if self.title is None and self.instructions is None:
            raise ValueError("Metadata change requires a title or instructions")
        if self.title is not None and not self.title.strip():
            raise ValueError("Context title must not be blank")
        if self.instructions is not None and not self.instructions.strip():
            raise ValueError("Context instructions must not be blank")
        if self.title is not None and self.title_source is ContextTitleSource.UNKNOWN:
            raise ValueError("A supplied title is either manual or automatic")
        if self.title_source is ContextTitleSource.AUTO and (
            self.title is None or self.instructions is not None
        ):
            raise ValueError("An automatic change proposes a title and nothing else")
        return self
