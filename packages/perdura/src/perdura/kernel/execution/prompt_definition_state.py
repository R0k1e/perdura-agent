"""One stored static front per distinct definition_digest."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Self

from perdura.abi.notice.message import ExternalProtocolData, admit_unique_members
from perdura.kernel.execution.agent_prompt_segments import RetainedDefinitionSegment
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identity_span import IdentitySpan
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    field_validator,
    model_validator,
)

_DefinitionSegment = Annotated[
    JsonValue,
    ExternalProtocolData(protocol="agent.prompt-definition"),
]
_SEGMENT_ADAPTER = TypeAdapter(RetainedDefinitionSegment)


class PromptDefinitionRecord(BaseModel):
    """The static front named by one definition_digest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    segment: _DefinitionSegment

    @field_validator("segment")
    @classmethod
    def _require_definition_segment(cls, value: JsonValue) -> JsonValue:
        _SEGMENT_ADAPTER.validate_python(value)
        return value

    @property
    def definition(self) -> RetainedDefinitionSegment:
        return _DEFINITIONS.of(
            self, lambda: _SEGMENT_ADAPTER.validate_python(self.segment)
        )


class PromptDefinitionState(BaseModel):
    """Every distinct static front this Job has sent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    records: tuple[PromptDefinitionRecord, ...] = ()

    @model_validator(mode="after")
    def _require_one_record_per_digest(self) -> Self:
        digests = tuple(record.digest for record in self.records)
        if len(digests) != len(set(digests)):
            raise ValueError(
                "PromptDefinitionState.records: a digest is stored once; "
                f"digests={digests!r}"
            )
        return self

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> PromptDefinitionState | None:
        """Decide one-record-per-digest over the records a command changed."""

        del candidate
        return admit_unique_members(
            cls,
            previous=previous,
            fields=fields,
            spans=spans,
            field="records",
            members=lambda state: state.records,
            key=lambda record: record.digest,
            refusal="PromptDefinitionState.records: a digest is stored once",
        )

    def by_digest(self) -> Mapping[str, PromptDefinitionRecord]:
        return _RECORDS_BY_DIGEST.of(
            self, lambda: {record.digest: record for record in self.records}
        )

    def get(self, digest: str) -> RetainedDefinitionSegment | None:
        record = self.by_digest().get(digest)
        if record is None:
            return None
        return record.definition

    def recorded_if_absent(
        self, digest: str, segment: RetainedDefinitionSegment
    ) -> PromptDefinitionState:
        if self.get(digest) is not None:
            return self
        dumped = segment.model_dump(mode="json")
        return PromptDefinitionState(
            records=(
                *self.records,
                PromptDefinitionRecord(digest=digest, segment=dumped),
            )
        )


_DEFINITIONS: DerivedIndex[PromptDefinitionRecord, RetainedDefinitionSegment] = (
    DerivedIndex()
)

_RECORDS_BY_DIGEST: DerivedIndex[
    PromptDefinitionState, Mapping[str, PromptDefinitionRecord]
] = DerivedIndex()

__all__ = ["PromptDefinitionRecord", "PromptDefinitionState"]
