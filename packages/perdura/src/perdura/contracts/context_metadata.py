"""Plane-independent inputs and results for the Context metadata use case."""

from typing import Self

from perdura.abi.context import ContextTitleSource
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ContextMetadataPatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    expected_revision: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1)
    instructions: str | None = Field(default=None, min_length=1)

    @field_validator("instructions")
    @classmethod
    def valid_instructions(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Context instructions must not be blank")
        return value

    @model_validator(mode="after")
    def _require_stated_metadata(self) -> Self:
        if self.title is None and self.instructions is None:
            raise ValueError("Metadata change requires a title or instructions")
        if self.title is not None and not self.title.strip():
            raise ValueError("Context title must not be blank")
        return self


class ContextMetadataResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    title: str = Field(min_length=1)
    instructions: str
    revision: int = Field(ge=0)
    title_source: ContextTitleSource = ContextTitleSource.UNKNOWN
